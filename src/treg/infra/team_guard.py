"""A team's deletion guard: a transaction-scoped advisory lock keyed by the team's id.

A writer of rows that name a team with no foreign key holds it shared; the team's deletion holds
it exclusive just before it deletes the team row, so a writer that got in first commits before the
deletion's last pass, and one that comes later finds no team. It replaces the row lock
(`FOR KEY SHARE` on `org`) a foreign key check or a share-locking read takes. That row lock, beside
the balance writes on the same row, makes PostgreSQL write a MultiXact per new locker; an advisory
lock lives in the lock manager and writes none (data-model.md, "Call-path tables have no foreign
key to `org`").

PostgreSQL only. SQLite has neither row locks nor advisory locks: every function here succeeds at
once, and the deletion runs alone on its file lock.
"""

from __future__ import annotations

from collections.abc import Iterable

from sqlalchemy import bindparam, func, select, text
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.types import Integer

# The two-key form of PostgreSQL's advisory locks: this namespace, then the team's id.
TEAM_GUARD = 0x7465616D  # "team"


def _postgres(db: AsyncSession) -> bool:
    return db.get_bind().dialect.name == "postgresql"


async def share(db: AsyncSession, org_id: int) -> None:
    """Hold the team's guard shared until this transaction ends, waiting while a deletion of the
    team holds it (bounded by the transaction's `lock_timeout`, when it set one)."""
    if _postgres(db):
        await db.execute(select(func.pg_advisory_xact_lock_shared(TEAM_GUARD, org_id)))


async def share_if_there(db: AsyncSession, org_id: int) -> bool:
    """`share`, then whether the team still exists: what a writer of one team's row asks before
    the insert a foreign key would otherwise have rejected."""
    await share(db, org_id)
    return (await db.execute(text("SELECT 1 FROM org WHERE id = :id"), {"id": org_id})).first() is not None


async def try_share(db: AsyncSession, org_ids: Iterable[int]) -> set[int]:
    """Hold the guard shared of each team that no deletion holds or waits for, without waiting,
    until this transaction ends. Returns the teams whose guard this transaction now holds."""
    wanted = sorted(set(org_ids))
    if not wanted or not _postgres(db):
        return set(wanted)
    rows = await db.execute(
        text("SELECT id FROM unnest(:ids) AS t(id) "
             "WHERE pg_try_advisory_xact_lock_shared(:ns, id)")
        .bindparams(bindparam("ids", type_=ARRAY(Integer))),
        {"ids": wanted, "ns": TEAM_GUARD})
    return set(rows.scalars())


async def exclusive(db: AsyncSession, org_id: int) -> None:
    """Hold the team's guard exclusive until this transaction ends: wait for every writer holding
    it shared to end, and keep new ones out (a waiting request already turns `try_share` away)."""
    if _postgres(db):
        await db.execute(select(func.pg_advisory_xact_lock(TEAM_GUARD, org_id)))
