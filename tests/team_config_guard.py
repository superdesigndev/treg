"""Fails a test whose code commits a change to a team's setup without moving its version.

The listeners in `infra/team_config_version.py` see every write a `Session` makes. This sees every
write there is: each statement on each engine, whoever sent it, checked when its transaction
commits. A new writer that goes around the session (a Core connection, a `text()` statement, a
driver call through an engine) is therefore named by the first test that runs it."""

from __future__ import annotations

import re
import sys
import weakref
from pathlib import Path

import greenlet
from sqlalchemy import Engine, TextClause, event

from treg.infra.team_config_version import REMEMBERED

WRITE = re.compile(r'\b(insert\s+into|update|delete\s+from)\s+(?:only\s+)?(?:public\.)?"?('
                   + "|".join(REMEMBERED) + r')"?(?=[\s(]|$)(.*)', re.I | re.S)
_SET = re.compile(r'(?:\bset\b|,)\s*"?(\w+)"?\s*=', re.I)
_TESTS = str(Path(__file__).resolve().parent)
unmoved: list[str] = []
# By connection, not in `Connection.info`: that asks an invalidated connection to reconnect.
_moved: weakref.WeakSet = weakref.WeakSet()
_writes: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()


def remembered_write(statement: str) -> str | None:
    """The table whose remembered columns `statement` writes, if it does."""
    if (found := WRITE.search(statement)) is None:
        return None
    verb, table, rest = found[1].lower(), found[2].lower(), found[3]
    if verb == "update":
        written = {name.lower() for name in _SET.findall(re.split(r"\bwhere\b", rest, flags=re.I)[0])}
        if written and written.isdisjoint(REMEMBERED[table]):
            return None
    if verb.startswith("delete") and not rest.strip():
        return None   # reset_db() emptying the table between tests
    return table


def _frames():
    current, frame = greenlet.getcurrent(), sys._getframe(2)
    while current is not None:
        while frame is not None:
            yield frame
            frame = frame.f_back
        current = current.parent
        frame = current.gr_frame if current is not None else None


def _sent(connection, cursor, statement, _parameters, context, _many) -> None:
    if "teamconfigversion" in statement and statement.lstrip()[:6].upper() == "INSERT":
        _moved.add(connection)
        return
    if (table := remembered_write(statement)) is None or cursor.rowcount == 0:
        return
    files = [frame.f_code.co_filename for frame in _frames()]
    by_hand = isinstance(getattr(getattr(context, "compiled", None), "statement", None), TextClause)
    through_session = not by_hand and any(name.endswith("sqlalchemy/orm/session.py") for name in files)
    if table == "secret" and through_session:
        return   # an end user's connection moves nothing: tests/test_team_config_version.py
    ours = next((name for name in files if "site-packages" not in name and "/lib/python" not in name
                 and name != __file__), "")
    if ours.startswith(_TESTS) and not through_session:
        return   # a test's own hand-written seed
    _writes.setdefault(connection, []).append(f"{ours}: {' '.join(statement.split())[:200]}")
    if connection.get_execution_options().get("isolation_level") == "AUTOCOMMIT":
        _ended(connection)


def _ended(connection) -> None:
    if connection not in _moved:
        unmoved.extend(_writes.get(connection, ()))
    _dropped(connection)


def _dropped(connection) -> None:
    _writes.pop(connection, None)
    _moved.discard(connection)


def install() -> None:
    if not event.contains(Engine, "after_cursor_execute", _sent):
        event.listen(Engine, "after_cursor_execute", _sent)
        event.listen(Engine, "commit", _ended)
        event.listen(Engine, "rollback", _dropped)
