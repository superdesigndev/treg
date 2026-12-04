"""archive: drop three single-column indexes that no query uses

Revision ID: 0146
Revises: 0145

`ix_archivekey_fetched_at`, `ix_archivekey_provider` and `ix_archivesnapshot_fetched_at` date from
the first archive tables. No code path reads through them: a key is found by its hash or its id,
retention walks id ranges, team erasure starts from the team's own rows, and the reports go by
endpoint or by the partial refresh index. Every insert still writes an entry into each, and every
recording moves `archivekey.fetched_at`, which an index on that column keeps from being a
heap-only update. Rows, constraints and every other index are untouched;
`ix_archivekey_endpoint_id` and `ix_archivesnapshot_refresh_fetched` stay, the admin archive pages
and the refresh count read through them.

Before any change, each of the three names is checked: an index of that name must be the plain,
non-unique, single-column btree on its table and column, or the revision refuses and drops
nothing. PostgreSQL then runs DROP INDEX CONCURRENTLY IF EXISTS outside a transaction, as 0091
does. It waits for the transactions already using the table and blocks no reads or writes; a lock
timeout drops nothing more and a second run continues, and the same statement removes an INVALID
index an interrupted drop left behind. Where an index is already gone, nothing is run for it.
SQLite: plain DROP INDEX IF EXISTS.

Release prerequisite: `archive.refresh_once` orders every key with a TTL by `fetched_at` with no
LIMIT, so without `ix_archivekey_fetched_at` an active refresh worker would sort them all. Release
the revision that removes the refresh worker first. Until that one is released, confirm before
upgrading that the worker is off (`archive_refresh_daily_cap` is 0); this is a hard prerequisite.

Rollback floor: 0146 is a contract revision because it removes indexes. Application queries remain
compatible with or without them. Downgrade recreates the three concurrently on PostgreSQL, but a
rebuild reads the whole table, and on a large one that is too slow for the 600 s statement
timeout. There, a rollback is the manual statements, one at a time, at a quiet hour, and only for
an index a reader really needs:

    CREATE INDEX CONCURRENTLY ix_archivekey_fetched_at ON archivekey (fetched_at);
    CREATE INDEX CONCURRENTLY ix_archivekey_provider ON archivekey (provider);
    CREATE INDEX CONCURRENTLY ix_archivesnapshot_fetched_at ON archivesnapshot (fetched_at);

Partial rollback: the downgrade rebuilds every one of the three that is missing or INVALID. After
rebuilding only the index a reader needs, stop there and leave 0146 applied. Run the Alembic
downgrade only once all three are rebuilt and valid; it then runs no DDL and only records itself.
"""
from collections.abc import Sequence
from contextlib import contextmanager

import sqlalchemy as sa
from alembic import op

revision: str = "0146"
down_revision: str | Sequence[str] | None = "0145"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None
contract = True

# table, column, index
INDEXES = (
    ("archivekey", "fetched_at", "ix_archivekey_fetched_at"),
    ("archivekey", "provider", "ix_archivekey_provider"),
    ("archivesnapshot", "fetched_at", "ix_archivesnapshot_fetched_at"),
)

# The index of that name in this schema: whether it is valid, and whether it is the plain
# non-unique single-column btree on that table and column.
_STATE = sa.text("""
    SELECT i.indisvalid AS valid,
           c.relkind = 'i' AND t.relname = :table AND am.amname = 'btree'
           AND NOT i.indisunique AND NOT i.indisprimary AND NOT i.indisexclusion
           AND i.indnatts = 1 AND i.indexprs IS NULL AND i.indpred IS NULL
           AND COALESCE((SELECT a.attname = :column FROM pg_attribute a
                         WHERE a.attrelid = i.indrelid AND a.attnum = i.indkey[0]), false)
           AS expected
    FROM pg_class c
    JOIN pg_namespace n ON n.oid = c.relnamespace
    JOIN pg_index i ON i.indexrelid = c.oid
    JOIN pg_class t ON t.oid = i.indrelid
    JOIN pg_am am ON am.oid = c.relam
    WHERE n.nspname = current_schema() AND c.relname = :name
""")

# Any relation of that name, an index or not: the name is taken.
_TAKEN = sa.text("""
    SELECT 1 FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
    WHERE n.nspname = current_schema() AND c.relname = :name
""")


def _refuse(table: str, column: str, index: str) -> RuntimeError:
    return RuntimeError(
        f"Refusing index migration: {index} is not the plain index on {table}({column})")


def _checked(bind) -> list[tuple[str, str, str, bool | None]]:
    """Each index with its state (None absent, else valid), failing before any change when one of
    the names belongs to another index."""
    checked = []
    for table, column, index in INDEXES:
        if bind.dialect.name == "postgresql":
            state = bind.execute(_STATE, {"table": table, "column": column, "name": index},
                                 ).mappings().one_or_none()
            if state is None:
                if bind.execute(_TAKEN, {"name": index}).scalar() is not None:
                    raise _refuse(table, column, index)
                checked.append((table, column, index, None))
                continue
            if state["expected"] is not True:
                raise _refuse(table, column, index)
            checked.append((table, column, index, bool(state["valid"])))
            continue
        found = next((i for i in sa.inspect(bind).get_indexes(table) if i["name"] == index), None)
        # SQLite reflection omits expression indexes and indexes of other tables. An existing
        # name it does not report must not be mistaken for a removed index.
        unreflected = found is None and bind.execute(sa.text(
            "SELECT 1 FROM sqlite_master WHERE type = 'index' AND name = :name"
        ), {"name": index}).scalar() is not None
        if unreflected or (found is not None and (
                found["unique"] or found["column_names"] != [column]
                or found.get("dialect_options"))):
            raise _refuse(table, column, index)
        checked.append((table, column, index, None if found is None else True))
    return checked


@contextmanager
def _concurrent():
    # CONCURRENTLY cannot run inside a transaction; alembic opens one by default. Restore the
    # caller's actual settings even when a drop or a build times out.
    with op.get_context().autocommit_block():
        bind = op.get_bind()
        settings = {name: bind.execute(sa.text(f"SHOW {name}")).scalar_one()
                    for name in ("lock_timeout", "statement_timeout")}
        try:
            bind.execute(sa.text("SET lock_timeout = '180s'"))
            bind.execute(sa.text("SET statement_timeout = '600s'"))
            yield bind
        finally:
            for name, value in settings.items():
                bind.execute(sa.text("SELECT set_config(:name, :value, false)"),
                             {"name": name, "value": value})


def upgrade() -> None:
    bind = op.get_bind()
    present = [(table, index) for table, _, index, state in _checked(bind) if state is not None]
    if not present:
        return
    if bind.dialect.name != "postgresql":
        for table, index in present:
            op.drop_index(index, table_name=table, if_exists=True)
        return
    with _concurrent():
        for table, index in present:
            op.drop_index(index, table_name=table, postgresql_concurrently=True, if_exists=True)


def downgrade() -> None:
    bind = op.get_bind()
    missing = [row for row in _checked(bind) if row[3] is not True]
    if not missing:
        return
    if bind.dialect.name != "postgresql":
        for table, column, index, _ in missing:
            op.create_index(index, table, [column])
        return
    with _concurrent():
        for table, column, index, state in missing:
            if state is False:   # left INVALID by an interrupted concurrent drop or build
                op.drop_index(index, table_name=table, postgresql_concurrently=True)
            op.create_index(index, table, [column], postgresql_concurrently=True,
                            if_not_exists=True)
