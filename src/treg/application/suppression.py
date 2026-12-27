"""The people opt-out list's only writer: staff add, check, list and remove entries.

An entry is kept only as the digest of the identifier's normalized form (`domain.suppression`), so
`list` shows why and when, never who; `check` answers for a given email, phone or profile. The call
path picks up a change within one refresh interval (`application/call/suppression.py`).
"""
from __future__ import annotations

import secrets
from datetime import datetime

from sqlalchemy import func, or_, select
from sqlalchemy.exc import IntegrityError

from ..config import get_settings
from ..domain import suppression as rules
from ..infra.db import admin_session_maker
from ..models import PeopleSuppression
from .phone_keys import digit_keys

NOTE_MAX = 500
REQUEST_MAX = 50  # values in one opt-out request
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
    return digit_keys(number, national)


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
    if kind == "email" and not value.isascii() and (legacy := _legacy_email(value)) not in (None, normalized):
        return normalized, legacy
    return (normalized,)


def _legacy_email(value: str) -> str | None:
    """The form a non-ASCII email was stored under before NFC and punycode (lowercase, the domain as
    written), so an entry added then is still found by `check` and by a new add."""
    e = value.strip().lower()
    local, _, domain = e.rpartition("@")
    if not local or not domain or "." not in domain:
        return None
    local = local.split("+", 1)[0]
    return f"{local}@{domain}" if local else None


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
            "created_at": row.created_at.isoformat(), "request_id": row.request_id}


def _note(note: str) -> str:
    note = (note or "").strip()
    if rules.note_names_someone(note):
        raise SuppressionError("invalid", "the note must say why, not who: no email, phone or LinkedIn profile in it")
    if len(note) > NOTE_MAX:
        raise SuppressionError("invalid", f"the note is longer than {NOTE_MAX} characters")
    return note


def _value(kind: str, value: str) -> tuple[tuple[str, ...], dict]:
    """The digests one value is stored under, and what to tell staff about it (codes only)."""
    if kind == "phone":
        number = _parse_phone(value)
        return _digests(kind, _number_keys(number)), {"warnings": _phone_warnings(number), "advice": PHONE_ADVICE}
    return _digests(kind, keys(kind, value)), {"warnings": []}


async def _write(values: list[tuple[str, tuple[str, ...]]], request_id: str, *, note: str, added_by: str,
                 request_received_at: datetime | None) -> list[tuple[PeopleSuppression, bool]]:
    """Put (kind, digests) on the list under `request_id`, in one transaction, each row with whether
    it is new; one already there under that id is returned as it is. The add to an empty list writes
    the key-check row for the key in use, replacing one another key wrote. Adds run one at a time,
    from reading the key state to the commit."""
    key = _key()
    retried = False
    while True:
        async with admin_session_maker() as db:
            await _serialize_adds(db)
            state, check_row = await _key_state(db, key)
            upgraded = await _upgrade_old_emails(db, values)
            out: list[tuple[PeopleSuppression, bool]] = []
            for kind, (digest, *extra) in values:
                existing = (await db.execute(select(PeopleSuppression).where(
                    PeopleSuppression.kind == kind, _holds(kind, (digest, *extra)),
                    PeopleSuppression.request_id == request_id).order_by(PeopleSuppression.id))).scalars().first()
                out.append((existing, False) if existing is not None else (PeopleSuppression(
                    kind=kind, digest=digest, extra_digests=" ".join(extra), note=note, added_by=added_by,
                    request_received_at=request_received_at, request_id=request_id), True))
            new = [row for row, created in out if created]
            if not new:
                if upgraded:
                    await db.commit()
                return out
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
                db.add_all(new)
                await db.commit()
            except IntegrityError:  # the same identifier, or a first entry, added at the same moment
                await db.rollback()
                if retried:
                    raise SuppressionError("conflict", "the list changed during this add twice; "
                                           "try again") from None
                retried = True
                continue
            for row in new:
                await db.refresh(row)
            return out


def _holds(kind: str, digests: tuple[str, ...]):
    """Rows of `kind` stored under `digests[0]`; for an email also rows under its old form, and rows
    that an upgrade gave `digests[0]` in `extra_digests`."""
    if kind != "email":
        return PeopleSuppression.digest == digests[0]
    return or_(PeopleSuppression.digest.in_(digests), PeopleSuppression.extra_digests.contains(digests[0]))


async def _upgrade_old_emails(db, values: list[tuple[str, tuple[str, ...]]]) -> bool:
    """Give every row stored under an email's old form (`_legacy_email`), in any request, the
    email's current digest in `extra_digests`, so the call path, which reads only the current form,
    refuses it again. Whether any row changed."""
    changed = False
    for kind, (digest, *old) in values:
        if kind != "email" or not old:
            continue
        for row in (await db.execute(select(PeopleSuppression).where(
                PeopleSuppression.kind == kind, PeopleSuppression.digest.in_(old)))).scalars():
            if digest not in row.extra_digests.split():
                row.extra_digests = " ".join([*row.extra_digests.split(), digest])
                changed = True
    return changed


async def add(kind: str, value: str, *, note: str, added_by: str,
              request_received_at: datetime | None = None) -> dict:
    """Put one identifier on the list alone (no request id), with every key it is stored under.
    Adding one already there alone returns the existing entry."""
    note = _note(note)
    digests, advice = _value(kind, value)
    [(row, created)] = await _write([(kind, digests)], "", note=note, added_by=added_by,
                                    request_received_at=request_received_at)
    return {**_public(row), **advice, "created": created}


async def add_request(values: list[tuple[str, str]], *, note: str, added_by: str,
                      request_received_at: datetime | None = None) -> dict:
    """Put every value of one opt-out request on the list under one new random request id, in one
    transaction: every value or none. The same value twice in a request is one entry. The id groups
    the entries for staff; it never removes anything by itself."""
    note = _note(note)
    if not values:
        raise SuppressionError("invalid", "a request needs at least one value")
    if len(values) > REQUEST_MAX:
        raise SuppressionError("invalid", f"a request holds at most {REQUEST_MAX} values")
    read = [(kind, *_value(kind, value)) for kind, value in values]
    unique = list({(kind, digests[0]): (kind, digests, advice) for kind, digests, advice in read}.values())
    request_id = secrets.token_urlsafe(24)
    written = await _write([(kind, digests) for kind, digests, _ in unique], request_id, note=note,
                           added_by=added_by, request_received_at=request_received_at)
    entries = [{**_public(row), **advice} for (row, _), (_, _, advice) in zip(written, unique)]
    return {"request_id": request_id, "entries": entries}


async def check(kind: str, value: str) -> dict:
    """Whether one identifier is on the list, and its entries when it is: one per request that
    listed it, the one added alone first, with each `request_id`. A phone is looked up as it is
    added, by its full international number. An email outside ASCII stored only under its old form
    is not blocked (the call path reads only the current form) until staff add it again."""
    digests = _digests(kind, keys(kind, value))
    async with admin_session_maker() as db:
        await _key_state(db, _key())
        rows = (await db.execute(select(PeopleSuppression).where(
            PeopleSuppression.kind == kind, _holds(kind, digests))
            .order_by(PeopleSuppression.request_id != "", PeopleSuppression.id))).scalars().all()
        found = [_public(row) for row in rows
                 if row.digest == digests[0] or digests[0] in row.extra_digests.split()]
        return {"blocked": bool(found), **({"entry": found[0], "entries": found} if found else {})}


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


async def remove_request(request_id: str) -> dict:
    """Take every entry of one opt-out request off the list (staff, after proof that the asker is the
    person). A value another request or a staff add also listed stays blocked by that entry. The
    empty id is no request, and the key-check row is never touched."""
    if not request_id:
        raise SuppressionError("invalid", "a request id is needed")
    async with admin_session_maker() as db:
        rows = (await db.execute(select(PeopleSuppression).where(
            PeopleSuppression.request_id == request_id,
            PeopleSuppression.kind.in_(rules.KINDS)))).scalars().all()
        if not rows:
            raise SuppressionError("not_found", "no such request")
        out = [_public(row) for row in rows]
        for row in rows:
            await db.delete(row)
        await db.commit()
        return {"request_id": request_id, "entries": out, "removed": True}
