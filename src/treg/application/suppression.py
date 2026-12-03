"""The people opt-out list's only writer: staff add, check, list and remove entries.

An entry is kept only as the digest of the identifier's normalized form (`domain.suppression`), so
`list` shows why and when, never who; `check` answers for a given email, phone or profile. The call
path picks up a change within one refresh interval (`application/call/suppression.py`).
"""
from __future__ import annotations

import re
from datetime import datetime

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from ..config import get_settings
from ..domain import suppression as rules
from ..infra.db import admin_session_maker
from ..models import PeopleSuppression

NOTE_MAX = 500
PHONE_ADVICE = "List only a phone that belongs to one person, never an office line."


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


def _parse_phone(raw: str):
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
    return number


def phone_keys(raw: str) -> tuple[str, ...]:
    """The digit keys one listed phone is stored under; the first is the full international number.

    The number must carry its country code (`+` or `00`). Keys: the country code with the national
    significant number (`33612345678`), the national significant number alone (`612345678`), and
    the digits of the national format, which carry the country's trunk prefix (`0612345678`;
    Russia's `8...`). The request check reads a request without this library, so each spelling a
    person writes meets one of them. Digits of any script are read as ASCII digits. Refused when the
    number cannot be parsed, is not a possible number, is possible only when dialled inside its own
    area (`+1 555 0123`), or its national number is shorter than any run the request check reads."""
    return _number_keys(_parse_phone(raw))


def _number_keys(number) -> tuple[str, ...]:
    import phonenumbers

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


def _phone_warnings(number) -> list[str]:
    """Warnings, never refusals. `landline` is only `FIXED_LINE`, never `FIXED_LINE_OR_MOBILE`
    (USA, Canada)."""
    import phonenumbers

    kind = phonenumbers.number_type(number)
    types = phonenumbers.PhoneNumberType
    found = []
    if kind == types.FIXED_LINE:
        found.append("landline")
    if kind in (types.TOLL_FREE, types.UAN, types.PREMIUM_RATE):
        found.append("not_personal")
    if not phonenumbers.is_valid_number(number):
        found.append("not_valid")
    return found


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


def _digests(kind: str, found: tuple[str, ...]) -> tuple[str, ...]:
    k = _key()
    return tuple(rules.digest(k, kind, n) for n in found)


_REFUSALS = {
    "mismatch": ("key_mismatch", "TREG_SUPPRESSION_KEY is not the key this list was written with"),
    "missing": ("key_check_missing", "the list has entries but no key-check row, so treg cannot tell "
                                     "which key wrote them: remove every entry, then add them again"),
}


async def _read_key_state(db, key: bytes | None) -> tuple[str, bool, PeopleSuppression | None]:
    """(state, blocks, the key-check row) for the list and `key`."""
    row = (await db.execute(select(PeopleSuppression).where(
        PeopleSuppression.kind == rules.KEYCHECK_KIND))).scalar_one_or_none()
    return (*rules.key_check_state(row.extra_digests if row else None, key, await _has_entries(db)), row)


async def _has_entries(db) -> bool:
    return (await db.execute(select(PeopleSuppression.id).where(
        PeopleSuppression.kind.in_(rules.KINDS)).limit(1))).first() is not None


async def _key_state(db, key: bytes) -> tuple[str, PeopleSuppression | None]:
    """The list's key-check state and row; refuses a key the list's entries cannot be trusted with."""
    state, blocks, row = await _read_key_state(db, key)
    if blocks:
        raise SuppressionError(*_REFUSALS[state])
    return state, row


# The two-key form of PostgreSQL's advisory locks: a namespace, then 0, the one list.
_ADD_LOCK = 0x73757070  # "supp"


async def _serialize_adds(db) -> None:
    """Hold the list's add lock until this transaction ends, so one add at a time reads the key
    state and writes. PostgreSQL only; SQLite has no advisory locks."""
    if db.get_bind().dialect.name == "postgresql":
        await db.execute(select(func.pg_advisory_xact_lock(_ADD_LOCK, 0)))


def _check_row(key: bytes) -> PeopleSuppression:
    return PeopleSuppression(kind=rules.KEYCHECK_KIND, digest=rules.KEYCHECK_KIND, note="key check",
                             extra_digests=rules.keycheck_digest(key), added_by="treg")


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
    returns the existing entry. The add to an empty list writes the key-check row for the key in
    use, replacing one another key wrote, in the same transaction. Adds run one at a time, from
    reading the key state to the commit."""
    note = (note or "").strip()
    if rules.note_names_someone(note):
        raise SuppressionError("invalid", "the note must say why, not who: no email, phone or LinkedIn profile in it")
    if len(note) > NOTE_MAX:
        raise SuppressionError("invalid", f"the note is longer than {NOTE_MAX} characters")
    if kind == "phone":
        number = _parse_phone(value)
        found = _number_keys(number)
        advice = {"warnings": _phone_warnings(number), "advice": PHONE_ADVICE}
    else:
        found = keys(kind, value)
        advice = {"warnings": []}
    digest, *extra = _digests(kind, found)
    key = _key()
    retried = False
    while True:
        async with admin_session_maker() as db:
            await _serialize_adds(db)
            state, check_row = await _key_state(db, key)
            existing = (await db.execute(select(PeopleSuppression).where(
                PeopleSuppression.kind == kind, PeopleSuppression.digest == digest))).scalar_one_or_none()
            if existing is not None:
                return {**_public(existing), **advice, "created": False}
            row = PeopleSuppression(kind=kind, digest=digest, extra_digests=" ".join(extra), note=note,
                                    added_by=added_by, request_received_at=request_received_at)
            try:
                if state != "ok":
                    if check_row is not None:
                        await db.delete(check_row)
                        await db.flush()
                    db.add(_check_row(key))
                    await db.flush()
                    if await _has_entries(db):  # an entry the new row would vouch for came in meanwhile
                        await db.rollback()
                        raise SuppressionError(*_REFUSALS[state])
                db.add(row)
                await db.commit()
            except IntegrityError:  # the same identifier, or a first entry, added at the same moment
                await db.rollback()
                if retried:
                    raise SuppressionError("conflict", "the list changed during this add twice; "
                                           "try again") from None
                retried = True
                continue
            await db.refresh(row)
            return {**_public(row), **advice, "created": True}


async def check(kind: str, value: str) -> dict:
    """Whether one identifier is on the list, and the entry when it is. A phone is looked up as it
    is added, by its full international number."""
    digest = _digests(kind, keys(kind, value))[0]
    async with admin_session_maker() as db:
        await _key_state(db, _key())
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
        state = (await _read_key_state(db, key.encode() if key else None))[0]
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
