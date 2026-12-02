"""The people opt-out list's only writer: staff add, check, list and remove entries.

An entry is kept only as the digest of the identifier's normalized form (`domain.suppression`), so
`list` shows why and when, never who; `check` answers for a given email, phone or profile. The call
path picks up a change within one refresh interval (`application/call/suppression.py`).
"""
from __future__ import annotations

from datetime import datetime

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from ..config import get_settings
from ..domain import suppression as rules
from ..infra.db import admin_session_maker
from ..models import PeopleSuppression

NOTE_MAX = 500


class SuppressionError(ValueError):
    """A request the list will not take, with the reason; `kind` picks the HTTP status."""

    def __init__(self, kind: str, message: str) -> None:
        super().__init__(message)
        self.kind = kind


def _key() -> bytes:
    k = get_settings().suppression_key
    if not k:
        raise SuppressionError("unconfigured", "TREG_SUPPRESSION_KEY is not set")
    return k.encode()


def _digest(kind: str, value: str) -> str:
    if kind not in rules.KINDS:
        raise SuppressionError("invalid", f"kind must be one of {', '.join(rules.KINDS)}")
    normalized = rules.normalize(kind, value)
    if normalized is None:
        raise SuppressionError("invalid", f"not a usable {kind}")
    return rules.digest(_key(), kind, normalized)


def reference(entry_id: int) -> str:
    return f"SUP-{entry_id:04d}"


def _public(row: PeopleSuppression) -> dict:
    return {"id": row.id, "ref": reference(row.id), "kind": row.kind, "note": row.note,
            "source": row.source, "added_by": row.added_by,
            "request_received_at": row.request_received_at.isoformat() if row.request_received_at else None,
            "created_at": row.created_at.isoformat()}


async def add(kind: str, value: str, *, note: str, added_by: str,
              request_received_at: datetime | None = None) -> dict:
    """Put one identifier on the list. Adding one already there returns the existing entry."""
    note = (note or "").strip()
    if rules.note_names_someone(note):
        raise SuppressionError("invalid", "the note must say why, not who: no email or phone in it")
    if len(note) > NOTE_MAX:
        raise SuppressionError("invalid", f"the note is longer than {NOTE_MAX} characters")
    digest = _digest(kind, value)
    async with admin_session_maker() as db:
        existing = (await db.execute(select(PeopleSuppression).where(
            PeopleSuppression.kind == kind, PeopleSuppression.digest == digest))).scalar_one_or_none()
        if existing is not None:
            return {**_public(existing), "created": False}
        row = PeopleSuppression(kind=kind, digest=digest, note=note, added_by=added_by,
                                request_received_at=request_received_at)
        db.add(row)
        try:
            await db.commit()
        except IntegrityError:  # the same identifier added at the same moment
            await db.rollback()
            row = (await db.execute(select(PeopleSuppression).where(
                PeopleSuppression.kind == kind, PeopleSuppression.digest == digest))).scalar_one()
            return {**_public(row), "created": False}
        await db.refresh(row)
        return {**_public(row), "created": True}


async def check(kind: str, value: str) -> dict:
    """Whether one identifier is on the list, and the entry when it is."""
    digest = _digest(kind, value)
    async with admin_session_maker() as db:
        row = (await db.execute(select(PeopleSuppression).where(
            PeopleSuppression.kind == kind, PeopleSuppression.digest == digest))).scalar_one_or_none()
        return {"blocked": row is not None, **({"entry": _public(row)} if row else {})}


async def entries(limit: int = 200, before_id: int | None = None) -> dict:
    """The newest entries first: why and when, never who."""
    async with admin_session_maker() as db:
        q = select(PeopleSuppression).order_by(PeopleSuppression.id.desc()).limit(limit)
        if before_id is not None:
            q = q.where(PeopleSuppression.id < before_id)
        rows = (await db.execute(q)).scalars().all()
        return {"items": [_public(r) for r in rows]}


async def remove(entry_id: int) -> dict:
    """Take one entry off the list (a mistaken add); the person is answered again within one
    `suppression_refresh_s` interval."""
    async with admin_session_maker() as db:
        row = await db.get(PeopleSuppression, entry_id)
        if row is None:
            raise SuppressionError("not_found", "no such entry")
        out = _public(row)
        await db.delete(row)
        await db.commit()
        return {**out, "removed": True}
