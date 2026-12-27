"""Which identity rows a committed transaction changed, told to whoever remembers callers.

Every write a session makes to a `User`, `Org`, `Membership`, `ApiKey` or `EnterpriseSSO` row is
announced once it commits, unless it touches only the columns in `_NOT_IDENTITY`. A bulk `update()`
or `delete()` names its row when its condition requires one id, and is announced as `EVERY_ROW`
otherwise.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from typing import Any

from sqlalchemy import event, inspect
from sqlalchemy.orm import ORMExecuteState, Session
from sqlalchemy.sql import operators
from sqlalchemy.sql.expression import BinaryExpression, BindParameter, BooleanClauseList, ColumnClause, TextClause

from ...models import ApiKey, EnterpriseSSO, Membership, Org, User

Row = tuple[str, int]
EVERY_ROW: Row = ("*", 0)
_PENDING = "identity_rows_changed"
_KINDS: dict[type, tuple[str, str]] = {
    User: ("user", "id"), Org: ("org", "id"), Membership: ("membership", "id"),
    ApiKey: ("key", "id"), EnterpriseSSO: ("org", "org_id"),
}
# Written on ordinary traffic, and no part of who a caller is or what they may do. A column missing
# here only costs a read; one listed wrongly would keep a stale caller.
_NOT_IDENTITY: dict[str, frozenset[str]] = {
    User.__tablename__: frozenset({
        "onboarded", "signup_promo_available", "email_verified_at", "lifecycle_email_off_at",
        "avatar_key", "referral_code"}),
    Org.__tablename__: frozenset({
        "balance_micro", "spent_today_micro", "spent_today_day", "autotopup_last_attempt_at",
        "autotopup_failures", "autotopup_recovery_pi"}),
    Membership.__tablename__: frozenset({"calls_today", "calls_today_day"}),
    ApiKey.__tablename__: frozenset({"last_used_at"}),
    EnterpriseSSO.__tablename__: frozenset(),
}
_ID_OF_TABLE = {model.__tablename__: named for model, named in _KINDS.items()}
_listeners: list[Callable[[frozenset[Row]], None]] = []


def subscribe(listener: Callable[[frozenset[Row]], None]) -> None:
    _listeners.append(listener)


def _note(session: Session, rows: Iterable[Row]) -> None:
    session.info.setdefault(_PENDING, set()).update(rows)


def _row(obj: Any) -> Row:
    kind, column = _KINDS[type(obj)]
    return kind, getattr(obj, column)


def _changes_identity(obj: Any) -> bool:
    ignored = _NOT_IDENTITY[obj.__tablename__]
    return any(attr.key not in ignored and attr.history.has_changes() for attr in inspect(obj).attrs)


@event.listens_for(Session, "after_flush")
def _flushed(session: Session, _context: Any) -> None:
    rows = {_row(obj) for obj in session.dirty if type(obj) in _KINDS and _changes_identity(obj)}
    rows |= {_row(obj) for obj in session.deleted if type(obj) in _KINDS}
    rows |= {_row(obj) for obj in session.new if isinstance(obj, EnterpriseSSO)}
    if rows:
        _note(session, rows)


def _sets_only(statement: Any, ignored: frozenset[str]) -> bool:
    """Whether an `update()` leaves every column but `ignored` as it is. Setting a column to itself
    is a row lock (`access.lock_user`), not a change."""
    values = getattr(statement, "_values", None)
    if not values:
        return False
    # `update()` keeps the keys of `values()` as columns for a mapped class, as names for a table.
    named = ((getattr(column, "key", column), value) for column, value in values.items())
    return all(name in ignored
               or (isinstance(value, ColumnClause) and value.key == name
                   and getattr(value.table, "name", None) == statement.table.name)
               for name, value in named)


def _target(statement: Any) -> Row:
    kind, id_column = _ID_OF_TABLE[statement.table.name]
    where = statement.whereclause
    if isinstance(where, BooleanClauseList):
        conditions = where.clauses if where.operator is operators.and_ else ()
    else:
        conditions = (where,)
    if any(isinstance(condition, TextClause) for condition in conditions):
        return EVERY_ROW   # its own OR would not be bracketed
    for condition in conditions:
        if (isinstance(condition, BinaryExpression) and condition.operator is operators.eq
                and isinstance(condition.left, ColumnClause) and condition.left.key == id_column
                and getattr(condition.left.table, "name", None) == statement.table.name
                and isinstance(condition.right, BindParameter)
                and isinstance(condition.right.effective_value, int)):
            return kind, condition.right.effective_value
    return EVERY_ROW


@event.listens_for(Session, "do_orm_execute")
def _executed(state: ORMExecuteState) -> None:
    if not (state.is_update or state.is_delete):
        return
    statement: Any = getattr(state.statement, "element", state.statement)
    ignored = _NOT_IDENTITY.get(getattr(statement.table, "name", ""))
    if ignored is None or (state.is_update and _sets_only(statement, ignored)):
        return
    _note(state.session, (EVERY_ROW if state.parameters else _target(statement),))


@event.listens_for(Session, "after_commit")
def _committed(session: Session) -> None:
    if session.in_nested_transaction():
        return   # a released savepoint: nothing is visible to others until the outer commit
    rows = session.info.pop(_PENDING, None)
    if rows:
        for listener in _listeners:
            listener(frozenset(rows))
