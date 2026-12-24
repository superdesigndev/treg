"""Staff routes for the people opt-out list: superadmin only, values never echoed, and an add
reaches the call path."""
from __future__ import annotations

import pytest

from treg.application import suppression as listing
from treg.application.call import suppression as call_suppression
from treg.application.call.types import CallFailure
from treg.config import get_settings
from treg.domain import suppression as rules

ADMIN = "staff-token-for-tests"
KEY = "test-suppression-key"


@pytest.fixture
def staff(monkeypatch):
    monkeypatch.setenv("TREG_ADMIN_TOKEN", ADMIN)
    monkeypatch.setenv("TREG_SUPPRESSION_ENABLED", "true")
    monkeypatch.setenv("TREG_SUPPRESSION_KEY", KEY)
    get_settings.cache_clear()
    yield {"X-Treg-Token": ADMIN}
    get_settings.cache_clear()


async def test_add_check_list_remove(clients, staff):
    add = await clients.post("/admin/suppression", headers=staff, json={
        "kind": "email", "value": "Jane.Doe+news@Acme.com", "note": "email request",
        "request_received_at": "2026-11-27T09:00:00Z", "actor": "staff@example.com"})
    assert add.status_code == 200, add.text
    entry = add.json()
    assert entry["created"] is True and entry["ref"].startswith("SUP-")
    assert entry["added_by"] == "admin:staff@example.com"
    assert entry["request_received_at"] == "2026-11-27T09:00:00"
    assert "acme" not in add.text.lower()

    again = await clients.post("/admin/suppression", headers=staff,
                               json={"kind": "email", "value": "jane.doe@acme.com"})
    assert again.json()["created"] is False and again.json()["id"] == entry["id"]

    hit = await clients.post("/admin/suppression/check", headers=staff,
                             json={"kind": "email", "value": "JANE.DOE@acme.com"})
    assert hit.json()["blocked"] is True and hit.json()["entry"]["ref"] == entry["ref"]
    miss = await clients.post("/admin/suppression/check", headers=staff,
                              json={"kind": "email", "value": "john@acme.com"})
    assert miss.json() == {"blocked": False}

    listed = (await clients.get("/admin/suppression", headers=staff)).json()["items"]
    assert [i["ref"] for i in listed] == [entry["ref"]]
    assert "acme" not in str(listed).lower()

    gone = await clients.delete(f"/admin/suppression/{entry['id']}", headers=staff)
    assert gone.json()["removed"] is True
    assert (await clients.post("/admin/suppression/check", headers=staff,
                               json={"kind": "email", "value": "jane.doe@acme.com"})).json() == {"blocked": False}


def _spellings(value: str) -> set[str]:
    keys = listing.phone_keys(value)
    return {*keys, "".join(c for c in value if c.isdigit())}


@pytest.mark.parametrize("value, warnings", [
    ("+44 20 7946 0018", ["landline"]),
    ("+44 7700 900123", ["not_valid"]),
    ("+1 212 555 0123", []),
])
async def test_a_listed_phone_warns_only_when_it_is_a_landline(clients, staff, value, warnings):
    add = await clients.post("/admin/suppression", headers=staff, json={"kind": "phone", "value": value})
    assert add.status_code == 200, add.text
    body = add.json()
    assert body["warnings"] == warnings and body["created"] is True
    assert body["advice"] == "List only a phone that belongs to one person, never an office line."
    fields = " ".join(str(v) for k, v in body.items() if k not in ("created_at", "request_received_at"))
    assert not any(d in fields for d in _spellings(value))


@pytest.mark.parametrize("kind, warnings", [
    ("MOBILE", []),
    ("TOLL_FREE", ["not_personal"]),
    ("UAN", ["not_personal"]),
    ("PREMIUM_RATE", ["not_personal"]),
    ("FIXED_LINE", ["landline"]),
])
async def test_a_valid_number_is_warned_by_its_type(clients, staff, monkeypatch, kind, warnings):
    import phonenumbers

    monkeypatch.setattr(phonenumbers, "number_type", lambda number: getattr(phonenumbers.PhoneNumberType, kind))
    add = await clients.post("/admin/suppression", headers=staff,
                             json={"kind": "phone", "value": "+44 20 7946 0018"})
    assert add.status_code == 200 and add.json()["warnings"] == warnings


async def test_a_possible_number_the_library_calls_invalid_is_added_with_a_warning(clients, staff):
    add = await clients.post("/admin/suppression", headers=staff,
                             json={"kind": "phone", "value": "+44 7700 900123"})
    assert add.status_code == 200 and add.json()["warnings"] == ["not_valid"]
    assert add.json()["created"] is True


async def test_the_warning_comes_back_when_the_entry_already_exists(clients, staff):
    body = {"kind": "phone", "value": "+44 20 7946 0018"}
    await clients.post("/admin/suppression", headers=staff, json=body)
    again = (await clients.post("/admin/suppression", headers=staff, json=body)).json()
    assert again["created"] is False and again["warnings"] == ["landline"] and "advice" in again


async def test_the_warning_comes_back_after_the_conflict_retry(clients, staff, monkeypatch):
    _concurrent_add_first(monkeypatch, KEY)
    r = await clients.post("/admin/suppression", headers=staff,
                           json={"kind": "phone", "value": "+44 20 7946 0018"})
    assert r.status_code == 200 and r.json()["created"] is True
    assert r.json()["warnings"] == ["landline"]


async def test_an_email_add_carries_no_warning_and_no_advice(clients, staff):
    body = (await clients.post("/admin/suppression", headers=staff,
                               json={"kind": "email", "value": "jane@acme.com"})).json()
    assert body["warnings"] == [] and "advice" not in body


@pytest.mark.parametrize("body, status", [
    ({"kind": "name", "value": "Jane"}, 422),
    ({"kind": "phone", "value": "123"}, 422),
    ({"kind": "email", "value": "jane@acme.com", "note": "asked by jane@acme.com"}, 422),
])
async def test_bad_adds_are_refused(clients, staff, body, status):
    r = await clients.post("/admin/suppression", headers=staff, json=body)
    assert r.status_code == status, r.text


@pytest.mark.parametrize("note", ["asked by jane@acme.com", "see linkedin.com/in/jane-doe"])
async def test_a_note_naming_someone_says_which_identifiers(clients, staff, note):
    r = await clients.post("/admin/suppression", headers=staff,
                           json={"kind": "email", "value": "jane@acme.com", "note": note})
    assert r.status_code == 422, r.text
    assert "email, phone or LinkedIn profile" in r.json()["detail"]


async def test_without_a_key_nothing_is_added(clients, staff, monkeypatch):
    monkeypatch.setenv("TREG_SUPPRESSION_KEY", "")
    get_settings.cache_clear()
    r = await clients.post("/admin/suppression", headers=staff,
                           json={"kind": "email", "value": "jane@acme.com"})
    assert r.status_code == 503


async def test_members_cannot_reach_the_list(clients, staff):
    r = await clients.post("/admin/suppression", json={"kind": "email", "value": "jane@acme.com"})
    assert r.status_code in (401, 403)
    r = await clients.get("/admin/suppression")
    assert r.status_code in (401, 403)


PEOPLE = {"id": "x.find", "people_data": True}

# One international and one local spelling per country.
PAIRS = [
    ("+1 415 555 0123", "(415) 555-0123"),
    ("+44 20 7946 0958", "020 7946 0958"),
    ("+49 30 12345678", "030 12345678"),
    ("+91 98765 43210", "098765 43210"),
    ("+33 6 12 34 56 78", "06 12 34 56 78"),
    ("+34 612 34 56 78", "612 34 56 78"),
    ("+31 6 12345678", "06 12345678"),
    ("+61 412 345 678", "0412 345 678"),
    ("+971 50 123 4567", "050 123 4567"),
    ("+65 6123 4567", "6123 4567"),
    ("+39 06 1234 5678", "06 1234 5678"),
    ("+7 912 345 67 89", "8 912 345 67 89"),
]


async def _refused(text: str) -> bool:
    try:
        await call_suppression.check_request(PEOPLE, [("phone", text)], "", b"", "")
    except CallFailure as exc:
        assert exc.status_code == 451
        return True
    return False


@pytest.fixture
async def listed(clients, staff):
    async def add(value: str) -> dict:
        r = await clients.post("/admin/suppression", headers=staff, json={"kind": "phone", "value": value})
        assert r.status_code == 200, r.text
        call_suppression.reset()
        await call_suppression.warm()
        return r.json()
    yield add
    call_suppression.reset()


@pytest.mark.parametrize("international, local", PAIRS)
async def test_a_phone_added_by_staff_is_refused_in_both_spellings(listed, international, local):
    await listed(international)
    assert await _refused(local)
    assert await _refused(international)
    assert not await _refused("+1 212 555 0199")


@pytest.mark.parametrize("written", [
    "0033 6 12 34 56 78", "011 33 6 12 34 56 78", "+33 (0)6 12 34 56 78", "+33 6 12 34 56 78 12",
    "06 12 34 56 78 12",
])
async def test_international_prefixes_a_bracketed_zero_and_an_extension_are_read(listed, written):
    await listed("+33 6 12 34 56 78")
    assert await _refused(written)


@pytest.mark.parametrize("listed_as, written", [
    ("+33 6 12 34 56 78", "+33 06 12 34 56 78"),
    ("+44 7911 123456", "+44 07911 123456"),
    ("+49 151 23456789", "+49 0151 23456789"),
])
async def test_a_trunk_zero_written_after_the_country_code_is_read(listed, listed_as, written):
    await listed(listed_as)
    assert await _refused(written)


@pytest.mark.parametrize("written", [
    "2025-12-12 34", "2025/12/12 34", "2025-12-12 (34)", "2025-12-12T34", "2025-12-12 34:00",
])
async def test_a_number_that_starts_like_a_date_is_refused(listed, written):
    await listed("+1 202 512 1234")
    assert await _refused(written)


@pytest.mark.parametrize("written", ["2026-12-03", "2026-12-03 10:15:00", "2026-12-03T10:15:00Z"])
async def test_a_date_alone_is_not_refused(listed, written):
    await listed("+1 202 612 0310")
    assert not await _refused(written)


@pytest.mark.parametrize("written", ["+١٤١٥٥٥٥٠١٢٣", "４１５５５５０１２３"])
async def test_a_phone_in_other_digits_is_refused(listed, written):
    await listed("+1 415 555 0123")
    assert await _refused(written)


async def test_an_add_written_with_00_is_the_same_entry(listed):
    first = await listed("+33 6 12 34 56 78")
    again = await listed("0033 612345678")
    assert again["created"] is False and again["id"] == first["id"]


async def test_removing_a_phone_removes_every_key(clients, staff, listed):
    entry = await listed("+33 6 12 34 56 78")
    assert await _refused("06 12 34 56 78")
    await clients.delete(f"/admin/suppression/{entry['id']}", headers=staff)
    call_suppression.reset()
    await call_suppression.warm()
    for written in ("06 12 34 56 78", "+33 6 12 34 56 78", "612345678"):
        assert not await _refused(written)


async def test_staff_check_reads_a_phone_as_it_is_added(clients, staff, listed):
    await listed("+33 6 12 34 56 78")
    hit = await clients.post("/admin/suppression/check", headers=staff,
                             json={"kind": "phone", "value": "0033 6 12 34 56 78"})
    assert hit.json()["blocked"] is True


@pytest.mark.parametrize("value, says", [
    ("06 12 34 56 78", "country code"),
    ("+33 abc", "not a phone number"),
    ("+", "not a phone number"),
    ("+33 6 12", "not a possible"),
    ("+1 415 555 0123 4567 89", "not a possible"),
    ("+290 2 1234", "shorter than 7"),
    ("+683 4002", "shorter than 7"),
])
async def test_a_phone_the_check_could_not_match_is_refused(clients, staff, value, says):
    r = await clients.post("/admin/suppression", headers=staff, json={"kind": "phone", "value": value})
    assert r.status_code == 422, r.text
    assert says in r.json()["detail"]


# The exact keys a listed phone is stored under, before the digest. Changing one stops every stored
# entry from matching that spelling.
@pytest.mark.parametrize("raw, want", [
    ("+1 415 555 0123", ("14155550123", "4155550123")),
    ("+44 20 7946 0958", ("442079460958", "2079460958", "02079460958")),
    ("+49 30 12345678", ("493012345678", "3012345678", "03012345678")),
    ("+91 98765 43210", ("919876543210", "9876543210", "09876543210")),
    ("+33 6 12 34 56 78", ("33612345678", "612345678", "0612345678")),
    ("0033 6 12 34 56 78", ("33612345678", "612345678", "0612345678")),
    ("+33 (0)6 12 34 56 78", ("33612345678", "612345678", "0612345678")),
    ("+34 612 34 56 78", ("34612345678", "612345678")),
    ("+31 6 12345678", ("31612345678", "612345678", "0612345678")),
    ("+61 412 345 678", ("61412345678", "412345678", "0412345678")),
    ("+971 50 123 4567", ("971501234567", "501234567", "0501234567")),
    ("+65 6123 4567", ("6561234567", "61234567")),
    ("+39 06 1234 5678", ("390612345678", "0612345678")),
    ("+7 912 345 67 89", ("79123456789", "9123456789", "89123456789")),
    ("+1 415 555 0123 ext. 12", ("14155550123", "4155550123")),
])
def test_phone_keys_are_pinned(raw, want):
    assert listing.phone_keys(raw) == want


@pytest.mark.parametrize("raw", ["415 555 0123", "06 12 34 56 78", "+33 6 12", "+", "+33 abc", "+683 4002"])
def test_a_phone_the_check_could_not_match_has_no_keys(raw):
    with pytest.raises(listing.SuppressionError):
        listing.phone_keys(raw)


@pytest.mark.parametrize("raw, want", [
    ("+١ ٤١٥ ٥٥٥ ٠١٢٣", ("14155550123", "4155550123")),
    ("００３３ ６ １２ ３４ ５６ ７８", ("33612345678", "612345678", "0612345678")),
])
def test_a_phone_in_other_digits_has_ascii_keys(raw, want):
    assert listing.phone_keys(raw) == want


async def test_a_local_only_number_is_refused(clients, staff):
    with pytest.raises(listing.SuppressionError, match="area code"):
        listing.phone_keys("+1 555 0123")
    r = await clients.post("/admin/suppression", headers=staff, json={"kind": "phone", "value": "+1 555 0123"})
    assert r.status_code == 422, r.text
    assert "area code" in r.json()["detail"]


def test_a_phone_is_keyed_by_phone_keys_only():
    assert listing.keys("phone", "+65 6123 4567") == ("6561234567", "61234567")
    assert listing.keys("email", "Jane@Acme.com") == ("jane@acme.com",)
    with pytest.raises(listing.SuppressionError):
        listing.keys("email", "nope")
    with pytest.raises(ValueError):
        rules.normalize("phone", "+65 6123 4567")


# --- the key-check row: proves the list's key, hidden from staff ---

async def _keycheck_rows() -> list:
    from sqlmodel import select

    from treg.infra.db import session_maker
    from treg.models import PeopleSuppression
    async with session_maker() as db:
        return (await db.execute(select(PeopleSuppression).where(
            PeopleSuppression.kind == rules.KEYCHECK_KIND))).scalars().all()


async def _write(*rows) -> None:
    from treg.infra.db import session_maker
    async with session_maker() as db:
        db.add_all(rows)
        await db.commit()


def _check_row(key: str):
    from treg.models import PeopleSuppression
    return PeopleSuppression(kind=rules.KEYCHECK_KIND, digest=rules.KEYCHECK_KIND, note="key check",
                             extra_digests=rules.keycheck_digest(key.encode()), added_by="treg")


def _entry(key: str, value: str = "jane@acme.com"):
    from treg.models import PeopleSuppression
    return PeopleSuppression(kind="email", note="test",
                             digest=rules.digest(key.encode(), "email", rules.normalize("email", value)))


def _use_key(monkeypatch, key: str) -> None:
    monkeypatch.setenv("TREG_SUPPRESSION_KEY", key)
    get_settings.cache_clear()


async def test_the_first_add_writes_one_key_check_row(clients, staff):
    assert await _keycheck_rows() == []
    for value in ("jane@acme.com", "john@acme.com"):
        r = await clients.post("/admin/suppression", headers=staff, json={"kind": "email", "value": value})
        assert r.status_code == 200, r.text
    rows = await _keycheck_rows()
    assert len(rows) == 1
    assert rows[0].digest == rules.KEYCHECK_KIND
    assert rows[0].extra_digests == rules.keycheck_digest(KEY.encode()) and rows[0].added_by == "treg"


async def test_the_key_check_row_is_hidden_from_the_list_and_cannot_be_removed(clients, staff):
    entry = (await clients.post("/admin/suppression", headers=staff,
                                json={"kind": "email", "value": "jane@acme.com"})).json()
    listed = (await clients.get("/admin/suppression", headers=staff)).json()
    assert [i["ref"] for i in listed["items"]] == [entry["ref"]]
    assert listed["key_check"] == "ok"
    check_id = (await _keycheck_rows())[0].id
    r = await clients.delete(f"/admin/suppression/{check_id}", headers=staff)
    assert r.status_code == 404, r.text
    assert len(await _keycheck_rows()) == 1
    r = await clients.post("/admin/suppression/check", headers=staff,
                           json={"kind": rules.KEYCHECK_KIND, "value": rules.KEYCHECK_VALUE})
    assert r.status_code == 422, r.text


async def test_an_empty_list_reports_missing_and_refuses_nothing(clients, staff):
    assert (await clients.get("/admin/suppression", headers=staff)).json()["key_check"] == "missing"
    r = await clients.post("/admin/suppression/check", headers=staff, json={"kind": "email", "value": "jane@acme.com"})
    assert r.status_code == 200 and r.json() == {"blocked": False}


async def test_without_a_key_the_list_reports_unconfigured(clients, staff, monkeypatch):
    await clients.post("/admin/suppression", headers=staff, json={"kind": "email", "value": "jane@acme.com"})
    _use_key(monkeypatch, "")
    listed = (await clients.get("/admin/suppression", headers=staff)).json()
    assert listed["key_check"] == "unconfigured" and len(listed["items"]) == 1


async def test_another_key_refuses_add_and_check(clients, staff, monkeypatch):
    await clients.post("/admin/suppression", headers=staff, json={"kind": "email", "value": "jane@acme.com"})
    _use_key(monkeypatch, "another-key")
    for path, body in (("/admin/suppression", {"kind": "email", "value": "john@acme.com"}),
                       ("/admin/suppression/check", {"kind": "email", "value": "jane@acme.com"})):
        r = await clients.post(path, headers=staff, json=body)
        assert r.status_code == 503, r.text
        assert "TREG_SUPPRESSION_KEY" in r.json()["detail"]
    listed = (await clients.get("/admin/suppression", headers=staff)).json()
    assert listed["key_check"] == "mismatch" and len(listed["items"]) == 1
    assert len(await _keycheck_rows()) == 1


async def test_entries_without_a_key_check_row_refuse_add_and_check(clients, staff):
    await _write(_entry("an-unknown-key"))
    for path, body in (("/admin/suppression", {"kind": "email", "value": "john@acme.com"}),
                       ("/admin/suppression/check", {"kind": "email", "value": "jane@acme.com"})):
        r = await clients.post(path, headers=staff, json=body)
        assert r.status_code == 503, r.text
        assert "no key-check row" in r.json()["detail"]
    listed = (await clients.get("/admin/suppression", headers=staff)).json()
    assert listed["key_check"] == "missing" and len(listed["items"]) == 1
    assert await _keycheck_rows() == []


async def test_removing_every_entry_lets_the_next_add_replace_the_key_check_row(clients, staff, monkeypatch):
    jane = (await clients.post("/admin/suppression", headers=staff,
                               json={"kind": "email", "value": "jane@acme.com"})).json()
    _use_key(monkeypatch, "the-new-key")
    r = await clients.post("/admin/suppression", headers=staff, json={"kind": "email", "value": "jane@acme.com"})
    assert r.status_code == 503, r.text
    assert (await clients.delete(f"/admin/suppression/{jane['id']}", headers=staff)).status_code == 200
    listed = (await clients.get("/admin/suppression", headers=staff)).json()
    assert listed == {"items": [], "key_check": "mismatch"}
    r = await clients.post("/admin/suppression/check", headers=staff, json={"kind": "email", "value": "jane@acme.com"})
    assert r.status_code == 200 and r.json() == {"blocked": False}

    r = await clients.post("/admin/suppression", headers=staff, json={"kind": "email", "value": "jane@acme.com"})
    assert r.status_code == 200 and r.json()["created"] is True
    rows = await _keycheck_rows()
    assert [row.extra_digests for row in rows] == [rules.keycheck_digest(b"the-new-key")]
    listed = (await clients.get("/admin/suppression", headers=staff)).json()
    assert listed["key_check"] == "ok" and len(listed["items"]) == 1
    hit = await clients.post("/admin/suppression/check", headers=staff, json={"kind": "email", "value": "jane@acme.com"})
    assert hit.json()["blocked"] is True


def _concurrent_add_first(monkeypatch, key: str) -> None:
    """Another add writes its key-check row and entry after this add read the list as empty."""
    real = listing._key_state
    calls = []

    async def raced(db, k):
        found = await real(db, k)
        if not calls:
            await _write(_check_row(key), _entry(key, "first@acme.com"))
        calls.append(1)
        return found

    monkeypatch.setattr(listing, "_key_state", raced)


async def test_a_concurrent_first_add_with_the_same_key_lets_this_add_through(clients, staff, monkeypatch):
    _concurrent_add_first(monkeypatch, KEY)
    r = await clients.post("/admin/suppression", headers=staff, json={"kind": "email", "value": "jane@acme.com"})
    assert r.status_code == 200 and r.json()["created"] is True
    assert len(await _keycheck_rows()) == 1
    listed = (await clients.get("/admin/suppression", headers=staff)).json()
    assert listed["key_check"] == "ok" and len(listed["items"]) == 2


async def test_a_concurrent_first_add_with_another_key_refuses_this_add(clients, staff, monkeypatch):
    _concurrent_add_first(monkeypatch, "another-key")
    r = await clients.post("/admin/suppression", headers=staff, json={"kind": "email", "value": "jane@acme.com"})
    assert r.status_code == 503, r.text
    assert "TREG_SUPPRESSION_KEY" in r.json()["detail"]
    rows = await _keycheck_rows()
    assert [row.extra_digests for row in rows] == [rules.keycheck_digest(b"another-key")]
    listed = (await clients.get("/admin/suppression", headers=staff)).json()
    assert listed["key_check"] == "mismatch" and len(listed["items"]) == 1


async def test_an_entry_raced_in_before_the_recount_refuses_this_add(clients, staff, monkeypatch):
    real = listing._has_entries
    calls = []

    async def has_entries(db):
        calls.append(1)
        if len(calls) == 2:  # the recount, after this add wrote its key-check row; one sqlite
            db.add(_entry("an-unknown-key", "first@acme.com"))  # writer, so the race is in this session
            await db.flush()
        return await real(db)

    monkeypatch.setattr(listing, "_has_entries", has_entries)
    r = await clients.post("/admin/suppression", headers=staff, json={"kind": "email", "value": "jane@acme.com"})
    assert r.status_code == 503, r.text
    assert "no key-check row" in r.json()["detail"]
    assert len(calls) == 2
    assert await _keycheck_rows() == []
    assert (await clients.get("/admin/suppression", headers=staff)).json() == {"items": [], "key_check": "missing"}


async def test_a_second_conflict_on_add_refuses_with_409(clients, staff, monkeypatch):
    await _write(_check_row(KEY))

    async def always_missing(db, k):
        return "missing", None

    monkeypatch.setattr(listing, "_key_state", always_missing)
    r = await clients.post("/admin/suppression", headers=staff, json={"kind": "email", "value": "jane@acme.com"})
    assert r.status_code == 409, r.text
    assert "try again" in r.json()["detail"]
    listed = (await clients.get("/admin/suppression", headers=staff)).json()
    assert listed["items"] == [] and len(await _keycheck_rows()) == 1


async def test_every_add_takes_the_list_lock_before_it_reads_the_key_state(clients, staff, monkeypatch):
    order = []
    real_lock, real_state = listing._serialize_adds, listing._key_state

    async def lock(db):
        order.append("lock")
        await real_lock(db)

    async def key_state(db, k):
        order.append("state")
        return await real_state(db, k)

    monkeypatch.setattr(listing, "_serialize_adds", lock)
    monkeypatch.setattr(listing, "_key_state", key_state)
    for value in ("jane@acme.com", "john@acme.com", "jane@acme.com"):  # missing, ok, ok and present
        r = await clients.post("/admin/suppression", headers=staff, json={"kind": "email", "value": value})
        assert r.status_code == 200, r.text
    _use_key(monkeypatch, "another-key")  # mismatch
    r = await clients.post("/admin/suppression", headers=staff, json={"kind": "email", "value": "ann@acme.com"})
    assert r.status_code == 503, r.text
    assert order == ["lock", "state"] * 4


# --- one opt-out request: its values share a random request id ---

async def _request(clients, staff, *values, note="opt-out form"):
    return await clients.post("/admin/suppression/request", headers=staff, json={
        "values": [{"kind": kind, "value": value} for kind, value in values], "note": note,
        "actor": "staff@ops.invalid"})


async def _blocked(kind: str, value: str) -> bool:
    call_suppression.reset()
    await call_suppression.warm()
    try:
        await call_suppression.check_request(PEOPLE, [(kind, value)], "", b"", "")
    except CallFailure as exc:
        assert exc.status_code == 451
        return True
    return False


JANE_VALUES = (("email", "jane@example.com"), ("email", "jane.work@example.com"),
               ("phone", "+1 415 555 0100"), ("linkedin", "https://www.linkedin.com/in/jane-example"))


async def test_a_request_adds_every_value_under_one_id_and_removes_them_together(clients, staff):
    r = await _request(clients, staff, *JANE_VALUES, ("email", "Jane@Example.com"))
    assert r.status_code == 200, r.text
    body = r.json()
    request_id = body["request_id"]
    assert len(request_id) >= 32 and len(body["entries"]) == 4
    assert {e["request_id"] for e in body["entries"]} == {request_id}
    assert "example" not in r.text.lower().replace(request_id.lower(), "")
    assert all([await _blocked(kind, value) for kind, value in JANE_VALUES])

    hit = (await clients.post("/admin/suppression/check", headers=staff,
                              json={"kind": "email", "value": "jane.work@example.com"})).json()
    assert hit["entry"]["request_id"] == request_id

    gone = await clients.delete(f"/admin/suppression/request/{request_id}", headers=staff)
    assert gone.status_code == 200 and len(gone.json()["entries"]) == 4
    assert not any([await _blocked(kind, value) for kind, value in JANE_VALUES])
    assert len(await _keycheck_rows()) == 1
    again = await clients.delete(f"/admin/suppression/request/{request_id}", headers=staff)
    assert again.status_code == 404


async def test_each_request_gets_its_own_id(clients, staff):
    first = (await _request(clients, staff, ("email", "jane@example.com"))).json()["request_id"]
    second = (await _request(clients, staff, ("email", "omar@example.com"))).json()["request_id"]
    assert first != second


async def test_a_value_two_requests_listed_stays_blocked_until_both_are_removed(clients, staff):
    jane = (await _request(clients, staff, ("email", "desk@example.com"), ("email", "jane@example.com"))).json()
    omar = (await _request(clients, staff, ("email", "desk@example.com"), ("email", "omar@example.com"))).json()
    hit = (await clients.post("/admin/suppression/check", headers=staff,
                              json={"kind": "email", "value": "desk@example.com"})).json()
    assert {e["request_id"] for e in hit["entries"]} == {jane["request_id"], omar["request_id"]}

    await clients.delete(f"/admin/suppression/request/{jane['request_id']}", headers=staff)
    assert await _blocked("email", "desk@example.com")
    assert not await _blocked("email", "jane@example.com")
    await clients.delete(f"/admin/suppression/request/{omar['request_id']}", headers=staff)
    assert not await _blocked("email", "desk@example.com")


async def test_a_value_added_alone_and_by_a_request_is_two_entries(clients, staff):
    alone = (await clients.post("/admin/suppression", headers=staff,
                                json={"kind": "email", "value": "jane@example.com"})).json()
    request = (await _request(clients, staff, ("email", "jane@example.com"))).json()
    hit = (await clients.post("/admin/suppression/check", headers=staff,
                              json={"kind": "email", "value": "jane@example.com"})).json()
    assert [e["id"] for e in hit["entries"]] == [alone["id"], request["entries"][0]["id"]]
    assert hit["entry"]["request_id"] == ""
    await clients.delete(f"/admin/suppression/request/{request['request_id']}", headers=staff)
    assert await _blocked("email", "jane@example.com")
    twice = (await clients.post("/admin/suppression", headers=staff,
                                json={"kind": "email", "value": "jane@example.com"})).json()
    assert twice["created"] is False and twice["id"] == alone["id"]


@pytest.mark.parametrize("values, note", [
    ((("email", "jane@example.com"), ("email", "nope")), "opt-out form"),
    ((("email", "jane@example.com"),), "for jane@example.com"),
    ((), "opt-out form"),
    (tuple(("email", f"p{n}@example.com") for n in range(listing.REQUEST_MAX + 1)), "opt-out form"),
])
async def test_a_bad_request_adds_nothing(clients, staff, values, note):
    r = await _request(clients, staff, *values, note=note)
    assert r.status_code == 422, r.text
    assert not await _blocked("email", "jane@example.com")


async def test_a_request_id_never_reaches_entries_added_alone_or_the_key_check_row(clients, staff):
    await clients.post("/admin/suppression", headers=staff, json={"kind": "email", "value": "jane@example.com"})
    with pytest.raises(listing.SuppressionError):
        await listing.remove_request("")
    assert await _blocked("email", "jane@example.com") and len(await _keycheck_rows()) == 1


@pytest.mark.parametrize("listed, written", [
    ("jane.doe@example.com", "jane.doe%40example.com"),
    ("jane.doe@example.com", "jane.doe&#64;example.com"),
    ("jane.doe@example.com", "jane.doe%2Bwork@example.com"),
    ("jane.doe@example.com", "jane.doe&amp;#64;example.com"),
    ("jané@exämple.com", "jané@xn--exmple-cua.com"),
    ("jané@exämple.com", "JANÉ@EXÄMPLE.COM"),
])
async def test_a_listed_email_is_refused_in_every_spelling(clients, staff, listed, written):
    r = await clients.post("/admin/suppression", headers=staff, json={"kind": "email", "value": listed})
    assert r.status_code == 200, r.text
    assert await _blocked("email", written)


async def test_a_listed_profile_is_refused_when_its_url_is_percent_encoded(clients, staff):
    r = await clients.post("/admin/suppression", headers=staff,
                           json={"kind": "linkedin", "value": "https://www.linkedin.com/in/jane-example"})
    assert r.status_code == 200, r.text
    assert await _blocked("linkedin_url", "https%3A%2F%2Fwww.linkedin.com%2Fin%2Fjane-example%2F")


async def _old_form_row(value: str, request_id: str = ""):
    old = listing._digests("email", (value,))  # the only form stored before NFC and punycode
    [(row, _)] = await listing._write([("email", old)], request_id, note="", added_by="staff@example.com",
                                      request_received_at=None)
    return row


async def test_an_email_outside_ascii_stored_in_its_old_form_is_blocked_again_after_one_add(clients, staff):
    row = await _old_form_row("jo@exämple.test")
    assert not (await listing.check("email", "jo@exämple.test"))["blocked"]
    assert not await _blocked("email", "jo@exämple.test")
    again = await listing.add("email", "JO@EXÄMPLE.TEST", note="", added_by="staff@example.com")
    assert again["id"] == row.id and again["created"] is False
    found = await listing.check("email", "jo@exämple.test")
    assert found["blocked"] and found["entry"]["id"] == row.id
    assert await _blocked("email", "jo@exämple.test")
    assert await _blocked("email", "jo@xn--exmple-cua.test")
    found = await listing.check("email", "jo@xn--exmple-cua.test")
    assert found["blocked"] and [e["id"] for e in found["entries"]] == [row.id]
    again = await listing.add("email", "jo@xn--exmple-cua.test", note="", added_by="staff@example.com")
    assert again["id"] == row.id and again["created"] is False
    assert len(listing.keys("email", "jane.doe@example.com")) == 1


async def test_a_request_with_an_old_form_email_blocks_it_again(clients, staff):
    row = await _old_form_row("jo@exämple.test", request_id="an-older-request-id-0123456789")
    added = await listing.add_request([("email", "jo@exämple.test")], note="", added_by="staff@example.com")
    assert added["entries"][0]["id"] != row.id
    assert await _blocked("email", "jo@exämple.test")
    found = await listing.check("email", "jo@exämple.test")
    assert {e["id"] for e in found["entries"]} == {row.id, added["entries"][0]["id"]}
