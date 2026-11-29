"""callrecord drops its `org_id` foreign key, so its inserts stop share-locking the team's org row

Revision ID: 0140
Revises: 0139
Create Date: 2026-11-29

Every insert into a table with a foreign key to `org` runs PostgreSQL's referential check, which
takes `FOR KEY SHARE` on the team's `org` row. Balance writes hold `FOR NO KEY UPDATE` on the same
row. The two do not block each other, but each new locker of a row that is already locked makes
PostgreSQL write a new MultiXact naming every current locker, so a busy team's concurrent inserts
and balance updates write MultiXacts that grow with the number of lockers. On PostgreSQL 16 the
MultiXact SLRUs are a few fixed pages behind one lock each, shared by the whole server: once they
thrash, unrelated inserts wait on `MultiXactOffsetSLRU` with no row-lock blocker.

`callrecord`: one row per call, written by the audit queue in batches of many teams' rows, so one
batch's foreign key checks held a share lock on every team it named until it committed, and under
MultiXact contention each check itself waited on the SLRU: a slow batch kept the busiest teams'
rows share-locked for minutes and made the contention worse. The audit writer now holds each
team's guard shared (`infra/team_guard.py`, an advisory lock that writes nothing to the row) and
drops the rows of a team that is gone or being deleted. Team deletion deletes these rows in
`ORG_SCOPED_MODELS` and again in `ORG_ROWS_WITHOUT_FOREIGN_KEY`, after taking the guard
exclusive. The `org_id` indexes stay.

Dropping it scans nothing, but it takes ACCESS EXCLUSIVE on `callrecord` and on `org`, and while it
waits for them every later query on either table queues behind it. The migration session's
`lock_timeout` (`TREG_MIGRATION_LOCK_TIMEOUT_S`, above `deadlock_timeout` so an ordinary
autovacuum in the way is cancelled) bounds that wait; a timeout fails the upgrade with the earlier
revisions applied, and `python -m treg upgrade` resumes here. The constraint can instead be dropped ahead of
the deploy, at a quiet moment; this revision then finds it gone and takes no lock. The release
preflight still refuses to start behind a session holding `callrecord` or `org` past
`TREG_MIGRATION_LOCK_HOLDER_MAX_XACT_S`, since it reads which tables a revision names, not whether
it will lock them.

Rollback floor: older code runs unchanged without the constraint, so the code can go back without
the downgrade (a forward commit that keeps this file); its audit writer takes no guard, so a row
queued for a team deleted meanwhile can then outlive the team. A deploy of a build that does not ship this
revision must downgrade first, from a build that does: `python -m treg upgrade` refuses a stamp
its build does not know (docs/context/ops/deploy.md, "Rolling back past a revision"). The
downgrade adds the constraint back NOT VALID, which checks only new rows and scans nothing.
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0140"
down_revision: str | Sequence[str] | None = "0139"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None
contract = True  # drops a constraint; see the rollback floor note

_POSTGRES_FK_NAME = "callrecord_org_id_fkey"
_SQLITE_FK_NAME = "fk_callrecord_org_id_org"
_NAMING_CONVENTION = {
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
}


def upgrade() -> None:
    if op.get_bind().dialect.name == "sqlite":
        # SQLite cannot drop a foreign key in place. Alembic's batch mode reflects and rebuilds the
        # table; the naming convention gives its unnamed FK a stable drop target.
        with op.batch_alter_table("callrecord", naming_convention=_NAMING_CONVENTION) as batch:
            batch.drop_constraint(_SQLITE_FK_NAME, type_="foreignkey")
        return
    # `DROP CONSTRAINT IF EXISTS` takes ACCESS EXCLUSIVE on `callrecord` even when there is no
    # constraint to drop, so a database where it was already dropped (by hand, ahead of the
    # deploy) is not locked again. Offline (`--sql`) there is no database to ask, so the check
    # is part of the emitted SQL.
    if op.get_context().as_sql:
        op.execute(_DROP_IF_PRESENT)
        return
    if not _constraint_exists():
        return
    op.execute(f"ALTER TABLE callrecord DROP CONSTRAINT IF EXISTS {_POSTGRES_FK_NAME}")


_DROP_IF_PRESENT = f"""DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_constraint WHERE conname = '{_POSTGRES_FK_NAME}'
               AND conrelid = 'callrecord'::regclass) THEN
        ALTER TABLE callrecord DROP CONSTRAINT {_POSTGRES_FK_NAME};
    END IF;
END $$"""


def _constraint_exists() -> bool:
    return op.get_bind().execute(sa.text(
        "SELECT 1 FROM pg_constraint WHERE conname = :name AND conrelid = 'callrecord'::regclass"),
        {"name": _POSTGRES_FK_NAME}).first() is not None


def downgrade() -> None:
    if op.get_bind().dialect.name == "sqlite":
        with op.batch_alter_table("callrecord", naming_convention=_NAMING_CONVENTION) as batch:
            batch.create_foreign_key(_SQLITE_FK_NAME, "org", ["org_id"], ["id"])
        return
    op.create_foreign_key(_POSTGRES_FK_NAME, "callrecord", "org", ["org_id"], ["id"],
                          postgresql_not_valid=True)
