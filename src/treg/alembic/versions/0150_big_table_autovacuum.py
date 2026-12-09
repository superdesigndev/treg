"""large append and archive tables: many small autovacuum passes instead of rare huge ones

Revision ID: 0150
Revises: 0149
Create Date: 2026-12-03

With the default scale factors autovacuum waits until a fixed share of a table has changed (a fifth
of its rows dead or inserted, a tenth before an analyze). On a large table that share is a very
large number of rows, so a pass comes rarely, has the whole backlog to read, and runs for hours
while it dirties pages and writes WAL as fast as the server-wide cost settings allow. These
per-table settings give the large tables many small passes, each at a bounded speed:

- `ledgerentry`, `callrecord`, `archivesnapshot` (rows are inserted and seldom changed): the insert
  scale factor goes to 0 and the insert threshold to a fixed row count, so a pass starts after that
  many inserted rows whatever the table's size.
- `archivekey`, `archivekeyorg` (rows are updated on every later answer or billed call): the same
  fixed insert threshold, and the dead-row scale factor goes from 0.2 to 0.02. `archivekey`'s TOAST
  table gets the same dead-row scale factor.
- All five: the analyze scale factor goes from 0.1 to 0.02, so the planner's estimates follow the
  table, and a per-table cost delay and cost limit cap how fast one pass dirties pages and writes
  WAL. A table with its own cost settings is left out of the balancing between autovacuum workers,
  so the cap holds whatever else is being vacuumed.
- `ledgerentry`, `callrecord`: `autovacuum_freeze_min_age` 0 freezes each page at its first
  vacuum. Their rows are not rewritten afterwards, so the freeze is done once, and a later forced
  freeze pass (the one PostgreSQL runs to prevent transaction id wraparound, which a waiting
  `ALTER` never cancels) finds little left to do.
- `idempotentcall`: a dead-row scale factor of 0.02 on the table and its TOAST table. Rows are
  written and deleted at the rate of calls; the revision records the value so every database has
  it.

`vacuum_index_cleanup` stays at its default, so a pass still removes dead index entries when there
are enough of them; turning it off would let the indexes of the updated tables grow.

This makes each pass smaller and spreads its WAL over time. It does not lower the total WAL the
tables' writes cause.

`ALTER TABLE ... SET (...)` of autovacuum storage parameters takes SHARE UPDATE EXCLUSIVE, which
does not block reads or writes. It waits for a running vacuum of the table under the migration's
lock timeout and retries; that wait makes PostgreSQL cancel an ordinary autovacuum of the table,
never a forced freeze pass, behind which the release preflight refuses to start
(docs/context/ops/deploy.md, "Refusing behind a long lock holder"). The six statements run in the
revision's one transaction. A table that already holds every value (set by an operator ahead of
the deploy, or by an earlier run) is left alone: no statement, no lock, no cancelled vacuum.
SQLite has no autovacuum: the revision only records itself there. The two insert parameters exist
from PostgreSQL 13; an older server gets the others.

Rollback floor: the expand-safety check counts the `ALTER` as non-additive, so 0150 is marked a
contract revision. It changes no column, index or constraint: code from before it reads and writes
these tables exactly as before. Downgrade resets every parameter this revision added to the
server's default, and keeps `idempotentcall`'s two values, which were in place before it.
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0150"
down_revision: str | Sequence[str] | None = "0149"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None
contract = True  # see the rollback floor note: table-level autovacuum parameters

_THROTTLE = {
    "autovacuum_vacuum_cost_delay": "10",
    "autovacuum_vacuum_cost_limit": "200",
}
_APPEND = {
    "autovacuum_vacuum_insert_scale_factor": "0",
    "autovacuum_vacuum_insert_threshold": "5000000",
    "autovacuum_analyze_scale_factor": "0.02",
}
_UPDATED = {
    "autovacuum_vacuum_scale_factor": "0.02",
    "autovacuum_vacuum_insert_scale_factor": "0",
    "autovacuum_vacuum_insert_threshold": "10000000",
    "autovacuum_analyze_scale_factor": "0.02",
}
_TOAST = "toast."
SETTINGS: dict[str, dict[str, str]] = {
    "ledgerentry": {**_APPEND, "autovacuum_freeze_min_age": "0", **_THROTTLE},
    "callrecord": {**_APPEND, "autovacuum_freeze_min_age": "0", **_THROTTLE},
    "archivesnapshot": {**_APPEND, **_THROTTLE},
    "archivekey": {
        **_UPDATED, **_THROTTLE,
        "toast.autovacuum_vacuum_scale_factor": "0.02",
        "toast.autovacuum_vacuum_cost_delay": "10",
        "toast.autovacuum_vacuum_cost_limit": "200",
    },
    "archivekeyorg": {**_UPDATED, **_THROTTLE},
    "idempotentcall": {
        "autovacuum_vacuum_scale_factor": "0.02",
        "toast.autovacuum_vacuum_scale_factor": "0.02",
    },
}
# In place before this revision, so downgrade leaves them.
KEPT_ON_DOWNGRADE = frozenset({"idempotentcall"})
_INSERT_SINCE = 130000   # server_version_num of PostgreSQL 13
_INSERT_PARAMETERS = frozenset({
    "autovacuum_vacuum_insert_scale_factor", "autovacuum_vacuum_insert_threshold",
})
_CURRENT = sa.text(
    "SELECT c.reloptions, t.reloptions FROM pg_class c "
    "LEFT JOIN pg_class t ON t.oid = c.reltoastrelid "
    "WHERE c.oid = CAST(:name AS regclass)")


def settings_for(server_version_num: int) -> dict[str, dict[str, str]]:
    """Per table, the parameters this server knows."""
    if server_version_num >= _INSERT_SINCE:
        return {table: dict(settings) for table, settings in SETTINGS.items()}
    return {table: {name: value for name, value in settings.items()
                    if name not in _INSERT_PARAMETERS}
            for table, settings in SETTINGS.items()}


def _server_settings() -> dict[str, dict[str, str]] | None:
    context = op.get_context()
    if context.dialect.name != "postgresql":
        return None
    if context.as_sql:
        return settings_for(_INSERT_SINCE)
    return settings_for(
        int(op.get_bind().exec_driver_sql("SHOW server_version_num").scalar_one()))


def _already_set(table: str, settings: dict[str, str]) -> bool:
    """Offline (`--sql`) there is no database to ask, so every statement is emitted."""
    if op.get_context().as_sql:
        return False
    row = op.get_bind().execute(_CURRENT, {"name": table}).one()
    current = {
        prefix + name: value
        for prefix, options in (("", row[0]), (_TOAST, row[1]))
        for name, value in (option.split("=", 1) for option in options or [])
    }
    return all(name in current and float(current[name]) == float(value)
               for name, value in settings.items())


def upgrade() -> None:
    tables = _server_settings()
    if tables is None:
        return
    for table, settings in tables.items():
        if _already_set(table, settings):
            continue
        op.execute(f"ALTER TABLE {table} SET ("
                   + ", ".join(f"{name} = {value}" for name, value in settings.items()) + ")")


def downgrade() -> None:
    tables = _server_settings()
    if tables is None:
        return
    for table, settings in tables.items():
        if table not in KEPT_ON_DOWNGRADE:
            op.execute(f"ALTER TABLE {table} RESET (" + ", ".join(settings) + ")")
