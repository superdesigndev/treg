"""The people opt-out list's only writer: staff add, check, list and remove entries.

An entry is kept only as the digest of the identifier's normalized form (`domain.suppression`), so
`list` shows why and when, never who; `check` answers for a given email, phone or profile. The call
path picks up a change within one refresh interval (`application/call/suppression.py`).
"""
from __future__ import annotations

import re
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


def phone_keys(raw: str) -> tuple[str, ...]:
    """The digit keys one listed phone is stored under; the first is the full international number.

    The number must carry its country code (`+` or `00`). Keys: the country code with the national
    significant number (`33612345678`), the national significant number alone (`612345678`), and
    the digits of the national format, which carry the country's trunk prefix (`0612345678`;
    Russia's `8...`). The request check reads a request without this library, so each spelling a
    person writes meets one of them. Digits of any script are read as ASCII digits. Refused when the
    number cannot be parsed, is not a possible number, is possible only when dialled inside its own
    area (`+1 555 0123`), or its national number is shorter than any run the request check reads."""
    import phonenumbers

    text = rules.ascii_digits((raw or "").strip())
    if text.startswith("00"):
        text = "+" + text[2:]
    if not text.startswith("+"):
        raise SuppressionError("invalid", "a phone must carry its country code: start it with + or 00")
    try:
        number = phonenumbers.parse(text, None)
    except phonenumbers.NumberParseException:
        raise SuppressionError("invalid", "not a phone number treg can read") from None
    number.extension = None
    possible = phonenumbers.is_possible_number_with_reason(number)
    if possible == phonenumbers.ValidationResult.IS_POSSIBLE_LOCAL_ONLY:
        raise SuppressionError("invalid", "a number dialled only inside its own area: "
                               "write the full number with its area code")
    if possible != phonenumbers.ValidationResult.IS_POSSIBLE:
        raise SuppressionError("invalid", "not a possible phone number for its country code")
    national = phonenumbers.national_significant_number(number)
    if len(national) < rules.PHONE_MIN:
        raise SuppressionError("invalid", f"the number without its country code is shorter than "
                               f"{rules.PHONE_MIN} digits, so no request could ever match it")
    local = re.sub(r"\D", "", phonenumbers.format_number(number, phonenumbers.PhoneNumberFormat.NATIONAL))
    return tuple(dict.fromkeys((f"{number.country_code}{national}", national, local)))


def keys(kind: str, value: str) -> tuple[str, ...]:
    """Every normalized form one identifier is stored under; the first is its row's `digest`."""
    if kind not in rules.KINDS:
        raise SuppressionError("invalid", f"kind must be one of {', '.join(rules.KINDS)}")
    if kind == "phone":
        return phone_keys(value)
    normalized = rules.normalize(kind, value)
    if normalized is None:
        raise SuppressionError("invalid", f"not a usable {kind}")
    return (normalized,)


def _digests(kind: str, value: str) -> tuple[str, ...]:
    found = keys(kind, value)
    k = _key()
    return tuple(rules.digest(k, kind, n) for n in found)


async def _key_check(db, key: bytes) -> str:
    """`ok` when the key-check row was written with `key`, `mismatch` when not, `missing` when the
    list has none."""
    found = (await db.execute(select(PeopleSuppression.digest).where(
        PeopleSuppression.kind == rules.KEYCHECK_KIND))).scalars().all()
    if not found:
        return "missing"
    return "ok" if all(d == rules.keycheck_digest(key) for d in found) else "mismatch"


def _refuse_mismatch(state: str) -> None:
    if state == "mismatch":
        raise SuppressionError("key_mismatch", "TREG_SUPPRESSION_KEY is not the key this list was written with")


async def _ensure_key_check(db, key: bytes) -> None:
    """Refuse a key the list was not written with; write the key-check row when the list has none."""
    state = await _key_check(db, key)
    _refuse_mismatch(state)
    if state == "missing":
        db.add(PeopleSuppression(kind=rules.KEYCHECK_KIND, digest=rules.keycheck_digest(key),
                                 note="key check", added_by="treg"))
        try:
            await db.commit()
        except IntegrityError:  # written by an add at the same moment
            await db.rollback()
            _refuse_mismatch(await _key_check(db, key))


def reference(entry_id: int) -> str:
    return f"SUP-{entry_id:04d}"


def _public(row: PeopleSuppression) -> dict:
    return {"id": row.id, "ref": reference(row.id), "kind": row.kind, "note": row.note,
            "source": row.source, "added_by": row.added_by,
            "request_received_at": row.request_received_at.isoformat() if row.request_received_at else None,
            "created_at": row.created_at.isoformat()}


async def add(kind: str, value: str, *, note: str, added_by: str,
              request_received_at: datetime | None = None) -> dict:
    """Put one identifier on the list, with every key it is stored under. Adding one already there
    returns the existing entry."""
    note = (note or "").strip()
    if rules.note_names_someone(note):
        raise SuppressionError("invalid", "the note must say why, not who: no email, phone or LinkedIn profile in it")
    if len(note) > NOTE_MAX:
        raise SuppressionError("invalid", f"the note is longer than {NOTE_MAX} characters")
    digest, *extra = _digests(kind, value)
    async with admin_session_maker() as db:
        await _ensure_key_check(db, _key())
        existing = (await db.execute(select(PeopleSuppression).where(
            PeopleSuppression.kind == kind, PeopleSuppression.digest == digest))).scalar_one_or_none()
        if existing is not None:
            return {**_public(existing), "created": False}
        row = PeopleSuppression(kind=kind, digest=digest, extra_digests=" ".join(extra), note=note,
                                added_by=added_by, request_received_at=request_received_at)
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
    """Whether one identifier is on the list, and the entry when it is. A phone is looked up as it
    is added, by its full international number."""
    digest = _digests(kind, value)[0]
    async with admin_session_maker() as db:
        _refuse_mismatch(await _key_check(db, _key()))
        row = (await db.execute(select(PeopleSuppression).where(
            PeopleSuppression.kind == kind, PeopleSuppression.digest == digest))).scalar_one_or_none()
        return {"blocked": row is not None, **({"entry": _public(row)} if row else {})}


async def entries(limit: int = 200, before_id: int | None = None) -> dict:
    """The newest entries first: why and when, never who; and whether the key in use is the list's
    (`key_check`: ok, mismatch, missing, or unconfigured with no key set). The key-check row is not
    an entry."""
    key = get_settings().suppression_key
    async with admin_session_maker() as db:
        q = (select(PeopleSuppression).where(PeopleSuppression.kind != rules.KEYCHECK_KIND)
             .order_by(PeopleSuppression.id.desc()).limit(limit))
        if before_id is not None:
            q = q.where(PeopleSuppression.id < before_id)
        rows = (await db.execute(q)).scalars().all()
        state = await _key_check(db, key.encode()) if key else "unconfigured"
        return {"items": [_public(r) for r in rows], "key_check": state}


async def remove(entry_id: int) -> dict:
    """Take one entry off the list (a mistaken add), every key with it; the person is answered again
    within one `suppression_refresh_s` interval."""
    async with admin_session_maker() as db:
        row = await db.get(PeopleSuppression, entry_id)
        if row is None or row.kind == rules.KEYCHECK_KIND:
            raise SuppressionError("not_found", "no such entry")
        out = _public(row)
        await db.delete(row)
        await db.commit()
        return {**out, "removed": True}
