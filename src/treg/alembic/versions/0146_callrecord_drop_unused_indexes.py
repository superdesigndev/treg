"""callrecord: drop the single-column tool_name index no query uses

Revision ID: 0146
Revises: 0145
Create Date: 2026-12-03

0001 declares a single-column index on `tool_name`. No query filters calls by tool name alone:
reports and rollups group by it inside an org or id window that `ix_callrecord_org_id_created_at`
or the primary key already bounds. Tool names are spread across the key space, so on the audit
table the index costs a random leaf write, often a full-page image, on every insert.

PostgreSQL checks every name first and refuses to drop a same-named index with another definition,
then uses DROP INDEX CONCURRENTLY IF EXISTS outside a transaction, like 0117. Each drop waits for
the transactions already using the table and blocks no reads or writes; run it off-peak. Where the
index is already gone, the revision only records itself. SQLite: plain DROP INDEX IF EXISTS.

Rollback floor: 0146 is a contract revision because it removes an index. Application queries remain
compatible; downgrade recreates it concurrently on PostgreSQL. That scans the whole table and
can outlast the 600 s statement timeout: build it by hand first (CREATE INDEX CONCURRENTLY with
the definition in `INDEXES`), and the downgrade finds it valid and only records itself.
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

_TABLE = "callrecord"
# index, its columns in order
INDEXES = (
    ("ix_callrecord_tool_name", ["tool_name"]),
)

# The index of that name in this schema: whether it is valid, and its table, method, whether it
# is unique, partial or on expressions, and its key columns in order.
_STATE = sa.text(
    "SELECT i.indisvalid AS valid, t.relname AS table_name, am.amname AS method, "
    "i.indisunique AS is_unique, i.indpred IS NULL AND i.indexprs IS NULL AS plain, "
    "i.indnatts = i.indnkeyatts AS no_include, "
    "array(SELECT a.attname::text FROM unnest(i.indkey::int2[]) WITH ORDINALITY AS k(attnum, ord) "
    "JOIN pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = k.attnum ORDER BY k.ord) "
    "AS columns "
    "FROM pg_class c JOIN pg_index i ON i.indexrelid = c.oid "
    "JOIN pg_class t ON t.oid = i.indrelid JOIN pg_am am ON am.oid = c.relam "
    "JOIN pg_namespace n ON n.oid = c.relnamespace "
    "WHERE n.nspname = current_schema() AND c.relname = :name")


def _refuse(name: str, columns: list[str]):
    raise RuntimeError(f"Refusing index migration: {name} is not {_TABLE}({', '.join(columns)})")


def _checked(bind) -> dict[str, bool | None]:
    """Each index's state (None absent, else valid), failing before any change when a name
    belongs to an index with another definition."""
    states: dict[str, bool | None] = {}
    for name, columns in INDEXES:
        if bind.dialect.name == "postgresql":
            state = bind.execute(_STATE, {"name": name}).mappings().one_or_none()
            if state is not None and not (
                    state["table_name"] == _TABLE and state["method"] == "btree"
                    and not state["is_unique"] and state["plain"] and state["no_include"]
                    and list(state["columns"]) == columns):
                _refuse(name, columns)
            states[name] = None if state is None else bool(state["valid"])
        else:
            found = next((i for i in sa.inspect(bind).get_indexes(_TABLE) if i["name"] == name), None)
            if found is not None and (found["unique"] or found["column_names"] != columns
                                      or found.get("dialect_options")):
                _refuse(name, columns)
            states[name] = None if found is None else True
    return states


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
    present = [name for name, state in _checked(bind).items() if state is not None]
    if not present:
        return
    if bind.dialect.name != "postgresql":
        for name in present:
            op.drop_index(name, table_name=_TABLE, if_exists=True)
        return
    with _concurrent():
        for name in present:
            op.drop_index(name, table_name=_TABLE, postgresql_concurrently=True, if_exists=True)


def downgrade() -> None:
    bind = op.get_bind()
    states = _checked(bind)
    if bind.dialect.name != "postgresql":
        for name, columns in INDEXES:
            if states[name] is None:
                op.create_index(name, _TABLE, columns)
        return
    if all(states[name] is True for name, _ in INDEXES):
        return
    with _concurrent():
        for name, columns in INDEXES:
            if states[name] is True:
                continue
            if states[name] is False:   # left INVALID by an interrupted concurrent build
                op.drop_index(name, table_name=_TABLE, postgresql_concurrently=True)
            op.create_index(name, _TABLE, columns, postgresql_concurrently=True, if_not_exists=True)
