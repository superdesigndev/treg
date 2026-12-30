"""The version of a team's setup: the only writer and reader of `teamconfigversion`.

The call path may keep a team's tools, credential metadata, capability pins and deny rules in memory
(`application/call/team_config.py`) because each call first compares this number, and a commit that
changes one of those rows moves it in the same transaction. The listeners below sit on every
`Session` and are installed by `infra.db`, so a process that can write the rows cannot do it without
them. The version is written last, just before COMMIT: its row lock lasts those two round trips, no
other lock is taken after it, and reading it takes no lock.

A write that names no single team moves the row `EVERY_TEAM`, which every reader compares too. SQL
sent outside a `Session` is not seen here; `tests/conftest.py` fails a test whose code does that, and
a migration that changes these rows calls `MOVE_EVERY_TEAM` (tests/test_team_config_version.py).
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import bindparam, column, event, inspect, select, table, text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession
from sqlalchemy.orm import ORMExecuteState, Session
from sqlalchemy.sql import operators
from sqlalchemy.sql.expression import BinaryExpression, BindParameter, BooleanClauseList, ColumnClause, TextClause

EVERY_TEAM = 0
Version = tuple[int, int]   # (the team's own, EVERY_TEAM's); 0 for a row that was never written

# What a remembered row holds, by table. The views in `application/call/team_config.py` have exactly
# these fields, so a column the call path reads always moves the version. No credential value.
REMEMBERED: dict[str, tuple[str, ...]] = {
    "tool": ("id", "org_id", "name", "owner", "base_url", "host", "bindings", "project_id"),
    "secret": ("id", "org_id", "name", "owner", "kind", "provider", "authorization_method",
               "granted_scopes", "resource_ref", "expires_at", "refreshable", "end_user_id"),
    "capabilitypin": ("id", "org_id", "capability", "provider"),
    "denyrule": ("id", "org_id", "user_id", "project_id", "host", "path_prefix", "method", "note"),
}

_MOVED = "team_config_moved"
_MOVE = ("INSERT INTO teamconfigversion (org_id, version) VALUES {rows} "
         "ON CONFLICT (org_id) DO UPDATE SET version = teamconfigversion.version + 1")
MOVE_EVERY_TEAM = _MOVE.format(rows=f"({EVERY_TEAM}, 1)")
_READ = text("SELECT org_id, version FROM teamconfigversion WHERE org_id IN (:org_id, 0)")


async def read(db: AsyncSession | AsyncConnection, org_id: int) -> Version:
    rows = dict((await db.execute(_READ, {"org_id": org_id})).tuples().all())
    return rows.get(org_id, 0), rows.get(EVERY_TEAM, 0)


def _note(session: Session, *org_ids: int | None) -> None:
    session.info.setdefault(_MOVED, set()).update(org_id for org_id in org_ids if org_id is not None)


def _is_end_users(obj: Any) -> bool:
    """An end user's connection is never remembered, unless it was the team's until this write."""
    return (getattr(obj, "end_user_id", None) is not None
            and not inspect(obj).attrs.end_user_id.history.deleted)


@event.listens_for(Session, "after_flush")
def _flushed(session: Session, _context: Any) -> None:
    for obj in (*session.new, *session.dirty, *session.deleted):
        remembered = REMEMBERED.get(getattr(obj, "__tablename__", ""))
        if remembered is None or _is_end_users(obj):
            continue
        attrs = inspect(obj).attrs
        if obj in session.deleted or any(attrs[name].history.has_changes() for name in remembered):
            _note(session, obj.org_id, *(attrs.org_id.history.deleted or ()))


def _equals(statement: Any, name: str) -> int | None:
    """The one integer `statement`'s condition requires column `name` to be, if it plainly does."""
    where = statement.whereclause
    if isinstance(where, BooleanClauseList):
        conditions = where.clauses if where.operator is operators.and_ else ()
    else:
        conditions = (where,)
    if any(isinstance(condition, TextClause) for condition in conditions):
        return None   # its own OR would not be bracketed
    for condition in conditions:
        if (isinstance(condition, BinaryExpression) and condition.operator is operators.eq
                and isinstance(condition.left, ColumnClause) and condition.left.key == name
                and getattr(condition.left.table, "name", None) == statement.table.name
                and isinstance(condition.right, BindParameter)
                and isinstance(condition.right.effective_value, int)):
            return condition.right.effective_value
    return None


def _set_columns(statement: Any) -> set[str] | None:
    """The columns an `update()` names, or None when it does not say plainly."""
    values = getattr(statement, "_values", None)
    return {getattr(key, "key", key) for key in values} if values else None


@event.listens_for(Session, "do_orm_execute")
def _executed(state: ORMExecuteState) -> None:
    if not (state.is_update or state.is_delete or state.is_insert):
        return
    statement: Any = getattr(state.statement, "element", state.statement)
    name = getattr(statement.table, "name", "")
    remembered = REMEMBERED.get(name)
    if remembered is None:
        return
    if state.is_update and (written := _set_columns(statement)) and written.isdisjoint(remembered):
        return
    if state.is_insert or state.parameters or (state.is_update and written and "org_id" in written):
        _note(state.session, EVERY_TEAM)
        return
    if (org_id := _equals(statement, "org_id")) is not None:
        _note(state.session, org_id)
        return
    if (row_id := _equals(statement, "id")) is None:
        _note(state.session, EVERY_TEAM)
        return
    # A row never changes team, so the team read before the write is the one it belongs to.
    columns = [column("org_id")] + ([column("end_user_id")] if name == "secret" else [])
    row = state.session.connection().execute(
        select(*columns).select_from(table(name)).where(column("id") == bindparam("row_id")),
        {"row_id": row_id}).first()
    if row is not None and (len(row) == 1 or row[1] is None or (written and "end_user_id" in written)):
        _note(state.session, row[0])


@event.listens_for(Session, "before_commit")
def _committing(session: Session) -> None:
    if session.in_nested_transaction():
        return   # a savepoint's rows are committed with the outer transaction
    session.flush()   # what the commit is about to write, so the version is its last statement
    moved = session.info.pop(_MOVED, None)
    if not moved:
        return
    # In one order everywhere, so two commits that move several teams cannot wait for each other.
    org_ids = sorted(moved)
    session.connection().execute(
        text(_MOVE.format(rows=", ".join(f"(:o{i}, 1)" for i in range(len(org_ids))))),
        {f"o{i}": org_id for i, org_id in enumerate(org_ids)})


@event.listens_for(Session, "after_soft_rollback")
def _rolled_back(session: Session, previous: Any) -> None:
    if previous.parent is None:
        session.info.pop(_MOVED, None)
