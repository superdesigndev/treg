"""Which identity rows a committed transaction changed, told to whoever remembers callers.

A row of `User`, `Org`, `Membership` or `ApiKey` that a session updated or deleted, and any
`EnterpriseSSO` row it wrote, is noted when the session flushes and announced once it commits. A
bulk `update()` bypasses the session's unit of work, so one that changes what a caller is names its
row with `note`.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable

from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from ...models import ApiKey, EnterpriseSSO, Membership, Org, User

Row = tuple[str, int]
_PENDING = "identity_rows_changed"
_listeners: list[Callable[[frozenset[Row]], None]] = []


def subscribe(listener: Callable[[frozenset[Row]], None]) -> None:
    if listener not in _listeners:
        _listeners.append(listener)


def note(db: AsyncSession, kind: str, row_id: int) -> None:
    """Announce `(kind, row_id)` when `db` commits."""
    db.sync_session.info.setdefault(_PENDING, set()).add((kind, row_id))


def _rows(obj: object) -> Iterable[Row]:
    if isinstance(obj, User):
        yield "user", obj.id
    elif isinstance(obj, Org):
        yield "org", obj.id
    elif isinstance(obj, Membership):
        yield "membership", obj.id
    elif isinstance(obj, ApiKey):
        yield "key", obj.id
    elif isinstance(obj, EnterpriseSSO):
        yield "org", obj.org_id


@event.listens_for(Session, "after_flush")
def _collect(session: Session, _context) -> None:
    changed = [obj for obj in session.dirty if session.is_modified(obj, include_collections=False)]
    changed += session.deleted
    changed += [obj for obj in session.new if isinstance(obj, EnterpriseSSO)]
    rows = {row for obj in changed for row in _rows(obj) if row[1] is not None}
    if rows:
        session.info.setdefault(_PENDING, set()).update(rows)


@event.listens_for(Session, "after_commit")
def _announce(session: Session) -> None:
    rows = session.info.pop(_PENDING, None)
    if rows:
        for listener in _listeners:
            listener(frozenset(rows))
