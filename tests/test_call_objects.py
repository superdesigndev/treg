"""Reading a call whose record is one object (`request_text` is not NULL): where it is looked for, what
each finding says to a customer, and that no reader falls back to the archive's tables."""

from __future__ import annotations

import asyncio
import json
import time
import weakref
from datetime import timedelta

import pytest
from sqlalchemy import select, update

from treg import archive
from treg.application import arena_insights, call_objects, evidence_retention, review_answers
from treg.application.call import idempotency, suppression
from treg.call_frames import MAX_ANSWER_BYTES, Body, Frame, pack
from treg.config import get_settings
from treg.domain.governance import call_object_cutoffs, call_object_jobs as jobs
from treg.infra import object_store
from treg.infra.db import session_maker
from treg.infra.object_store import ObjectStoreError, call_name
from treg.models import ArchiveKey, ArchiveSnapshot, CallRecord, CallReview, IdempotentCall
from treg.timeutil import utcnow_naive
from test_idempotency_retention import _link
from test_marketplace_call import _seed_answer, platform_on  # noqa: F401
from test_old_calls import (  # noqa: F401
    COPIED, LINE, _admin, _insert, call, ch, clickhouse_login, needs_clickhouse, text_column)
from test_suppression_call import _block, suppression_on  # noqa: F401

REF = "0123456789abcdef0123456789abcdef"
ANSWER = b'{"name":"kept in an object"}'
MARKER = "asked-by-a-customer"
OLD = timedelta(minutes=11)


@pytest.fixture(autouse=True)
def no_bucket(monkeypatch):
    """Whatever this machine's environment names."""
    for name in ("endpoint", "bucket", "access_key_id", "secret_access_key"):
        monkeypatch.setattr(get_settings(), f"archive_object_store_{name}", "")


class Bucket:
    """Object storage as a reader sees it. `before` runs at the start of each read."""

    def __init__(self):
        self.objects: dict[str, bytes] = {}
        self.asked: list[str] = []
        self.before = None

    async def get_call(self, name: str) -> bytes | None:
        self.asked.append(name)
        if self.before is not None:
            await self.before()
        return self.objects.get(name)


@pytest.fixture
def bucket():
    call_objects.use_store(made := Bucket())
    yield made
    call_objects.use_store(None)


@pytest.fixture
async def org(clients) -> int:
    return (await clients.get("/orgs")).json()[0]["org_id"]


def frame(org_id: int, ref: str = REF, *, answer: Body | bytes = ANSWER, request: Body | bytes = b'{"q":1}',
          **facts) -> Frame:
    return Frame(org_id, ref, {"method": "POST", "url": f"https://api.example.test/find?q={MARKER}", "status_code": 200,
                               "media_type": "application/json", "fetched_at": "2026-01-02T03:04:05",
                               "endpoint_id": "apollo.people.search", "key_hash": "k",
                               "called_at": "2026-01-02T03:04:04", **facts},
                 request if isinstance(request, Body) else Body.kept(request),
                 answer if isinstance(answer, Body) else Body.kept(answer))


async def add(*rows) -> None:
    async with session_maker() as db:
        db.add_all(rows)
        await db.commit()


def row(org_id: int, ref: str = REF, *, answer: bytes = ANSWER, age: timedelta = OLD, **fields) -> CallRecord:
    return CallRecord(**{
        "org_id": org_id, "user_email": "a@example.test", "tool_name": "x", "method": "POST", "path": "https://api.example.test",
        "status_code": 200, "call_ref": ref, "endpoint_id": "apollo.people.search", "provider": "apollo",
        "credential_tier": "platform", "archive_key_hash": "k", "archive_content_hash": archive.content_hash(answer),
        "request_text": MARKER, "created_at": utcnow_naive() - age, **fields})


async def in_queue(org_id: int, made: Frame) -> None:
    async with session_maker() as db:
        assert await jobs.queue_put(db, org_id=org_id, call_ref=made.call_ref, body=pack(made),
                                    called_at=utcnow_naive()) == "queued"
        await db.commit()


async def in_old_tables(answer: bytes = ANSWER, key_hash: str = "k") -> None:
    """The same question and the same answer, on file in the archive's tables."""
    async with session_maker() as db:
        db.add(key := ArchiveKey(key_hash=key_hash, endpoint_id="apollo.people.search", req_method="POST", req_url="u"))
        await db.flush()
        db.add(ArchiveSnapshot(key_id=key.id, version=1, content_hash=archive.content_hash(answer), body=answer,
                               size_bytes=len(answer), body_storage="db"))
        await db.commit()


def read(org_id: int, answer: bytes = ANSWER):
    return call_objects.read(row(org_id, answer=answer))


async def result(clients, ref: str = REF, **headers) -> dict:
    r = await clients.get(f"/calls/{ref}/result", headers=headers)
    assert r.status_code == 200, r.text
    return r.json()


# --- where it is looked for -----------------------------------------------------------------------


async def test_a_queued_call_is_read_without_storage(clients, org, bucket):
    await in_queue(org, frame(org))
    assert (await read(org)).answer.data == ANSWER and bucket.asked == []


async def test_a_parked_upload_is_still_read(clients, org, bucket):
    await in_queue(org, frame(org))
    async with session_maker() as db:
        [job] = await jobs.claim(db, limit=1, lease=timedelta(minutes=1))
        assert await jobs.park(db, job, reason="conflict")
        await db.commit()
    assert (await read(org)).answer.data == ANSWER


async def test_a_call_that_moves_into_the_queue_meanwhile_is_found(clients, org, bucket):
    """Its uploader gave up between the first look and the answer of storage."""
    bucket.before = lambda: in_queue(org, frame(org))
    assert (await read(org)).answer.data == ANSWER and len(bucket.asked) == 1


async def test_a_call_to_be_deleted_is_gone_at_once(clients, org, bucket):
    bucket.objects[call_name(org, REF)] = pack(frame(org))
    assert await read(org) is not None
    async with session_maker() as db:
        await jobs.queue_deletes(db, org_id=org, call_refs=[REF])
        await db.commit()
    assert await read(org) is None


async def test_no_database_connection_is_held_while_storage_answers(clients, org, bucket, connections_held_here):
    await add(row(org))
    bucket.objects[call_name(org, REF)] = pack(frame(org))
    held = []

    async def look():
        held.append(connections_held_here())
    bucket.before = look
    assert (await result(clients))["stored"] is True
    assert held == [0]


@pytest.mark.parametrize("failures, found", [(1, True), (2, False)])
async def test_one_failed_read_is_tried_again(clients, org, bucket, failures, found):
    bucket.objects[call_name(org, REF)] = pack(frame(org))

    async def fail():
        if len(bucket.asked) <= failures:
            raise ObjectStoreError("upstream_error")
    bucket.before = fail
    if found:
        assert await read(org) is not None
    else:
        with pytest.raises(call_objects.Unreachable):
            await read(org)


async def test_a_call_queued_while_storage_fails_is_found(clients, org, bucket):
    async def fail():
        if len(bucket.asked) == 1:
            await in_queue(org, frame(org))
        raise ObjectStoreError("upstream_error")
    bucket.before = fail
    assert (await read(org)).answer.data == ANSWER and len(bucket.asked) == 2


async def test_a_refused_read_is_not_tried_again(clients, org, bucket):
    async def refuse():
        raise ObjectStoreError("permission_denied")
    bucket.before = refuse
    with pytest.raises(call_objects.Unreachable):
        await read(org)
    assert len(bucket.asked) == 1


async def test_storage_that_does_not_answer_is_given_up_after_one_timeout(clients, org, bucket, monkeypatch):
    monkeypatch.setattr(get_settings(), "archive_r2_read_timeout_s", 0.4)

    async def hang():
        await asyncio.sleep(30)
    bucket.before = hang
    began = time.monotonic()
    with pytest.raises(call_objects.Unreachable):
        await read(org)
    assert len(bucket.asked) == 2 and time.monotonic() - began < 0.6


async def test_a_process_without_a_bucket_does_not_say_that_the_call_is_gone(clients, org):
    with pytest.raises(call_objects.Unreachable):
        await read(org)


def test_the_store_is_open_whenever_a_bucket_is_configured_and_takes_a_whole_frame(monkeypatch):
    """Whatever the archive's own switches and limit say."""
    s = get_settings()
    for name, value in {"endpoint": f"https://{'a' * 32}.r2.cloudflarestorage.com", "bucket": "calls",
                        "access_key_id": "id", "secret_access_key": "secret"}.items():
        monkeypatch.setattr(s, f"archive_object_store_{name}", value)
    monkeypatch.setattr(s, "archive_mode", "off")
    monkeypatch.setattr(s, "archive_max_body_bytes", 10)
    opened = call_objects.store()
    assert isinstance(opened, object_store.R2ObjectStore) and opened._max_bytes > MAX_ANSWER_BYTES
    assert call_objects.store() is opened


@pytest.mark.parametrize("stored", [
    lambda org: b"TREGCALL1\n" + MARKER.encode(),
    lambda org: pack(frame(org + 1)),
    lambda org: pack(frame(org, f"{REF}:r1")),
    lambda org: pack(frame(org, answer=b'{"another":"answer"}')),
    lambda org: pack(Frame(org, REF, {"url": MARKER}, Body.kept(b""), Body.kept(ANSWER))),
    lambda org: pack(frame(org, endpoint_id="apollo.people.match")),
    lambda org: pack(frame(org, key_hash="another")),
    lambda org: pack(frame(org, called_at="yesterday")),
    lambda org: pack(frame(org, called_at="2026-01-02T03:04:04+00:00")),
], ids=["damaged", "another-team", "another-call", "another-answer", "facts-missing", "another-endpoint",
        "another-question", "no-moment", "moment-with-an-offset"])
async def test_an_object_that_is_not_this_rows_is_never_shown_or_logged(clients, org, bucket, caplog, stored):
    await add(row(org))
    bucket.objects[call_name(org, REF)] = stored(org)
    shown = await result(clients)
    assert (shown["stored"], shown["request"], shown["response"]) == (False, None, None)
    assert shown["note"].startswith("expired:")
    assert "call object cannot be used" in caplog.text and MARKER not in caplog.text


@pytest.mark.parametrize("how", ["cutoff", "erasure"])
@pytest.mark.parametrize("queued", [True, False], ids=["queued", "stored"])
async def test_a_call_erased_during_the_read_is_not_returned(clients, org, bucket, monkeypatch, how, queued):
    """Its row was read before the erasure, and the bytes were on their way."""
    async def erase():
        async with session_maker() as db:
            if how == "cutoff":
                now = utcnow_naive()
                await call_object_cutoffs.erase_before(db, org, now, again_at=now)
            else:
                await evidence_retention.erase_for_calls(db, org, evidence=[], unlink=[REF], trim=[REF])
                await jobs.queue_deletes(db, org_id=org, call_refs=[REF])
            await db.commit()
    await add(row(org))
    if queued:
        await in_queue(org, frame(org))
    else:
        bucket.objects[call_name(org, REF)] = pack(frame(org))
    assert (await result(clients))["stored"] is True

    async def unpack_after_erasure(function, *args, **kwargs):
        await erase()
        return function(*args, **kwargs)
    if queued:
        monkeypatch.setattr(call_objects.asyncio, "to_thread", unpack_after_erasure)
    else:
        bucket.before = erase
    shown = await result(clients)
    assert (shown["stored"], shown["response"]) == (False, None)


async def test_a_call_that_began_after_the_cutoff_is_still_read(clients, org, bucket):
    now = utcnow_naive()
    async with session_maker() as db:
        await call_object_cutoffs.erase_before(db, org, now, again_at=now)
        await db.commit()
    bucket.objects[call_name(org, REF)] = pack(frame(org, called_at=now.isoformat()))
    assert await read(org) is not None


# --- what a customer reads ------------------------------------------------------------------------


async def test_a_direct_result_is_the_objects_question_and_answer(clients, org, bucket):
    await add(row(org))
    bucket.objects[call_name(org, REF)] = pack(frame(org))
    shown = await result(clients)
    assert shown["stored"] is True and shown["note"] is None
    assert shown["request"] == {"method": "POST", "url": f"https://api.example.test/find?q={MARKER}", "body_text": '{"q":1}'}
    assert shown["response"] == {"status_code": 200, "media_type": "application/json", "size_bytes": len(ANSWER),
                                 "fetched_at": "2026-01-02T03:04:05", "origin": "caller", "version": 1,
                                 "body_text": ANSWER.decode()}


async def test_an_empty_request_text_also_means_an_object(clients, org, bucket):
    await add(row(org, request_text=""))
    bucket.objects[call_name(org, REF)] = pack(frame(org))
    assert (await result(clients))["stored"] is True


async def test_an_object_is_shown_as_the_archive_shows_an_answer(clients, org, bucket, monkeypatch):
    """The same answer from either place: treg's key masked."""
    monkeypatch.setenv("TREG_PLATFORM_KEY_APOLLO", "PLATFORM-APOLLO-KEY-9f2c71d0")
    get_settings.cache_clear()
    quoting = b'{"next":"https://api.example.test/?api_key=PLATFORM-APOLLO-KEY-9f2c71d0"}'
    await in_old_tables(quoting)
    await add(row(org, answer=quoting), row(org, "f" * 32, answer=quoting, request_text=None))
    bucket.objects[call_name(org, REF)] = pack(frame(org, answer=quoting))
    shown, old_way = [(await result(clients, ref))["response"]["body_text"] for ref in (REF, "f" * 32)]
    assert shown == old_way and "PLATFORM-APOLLO-KEY" not in shown


async def test_an_object_that_names_an_opted_out_person_is_withheld(clients, org, bucket, suppression_on, monkeypatch):
    await suppression.warm()
    monkeypatch.setattr(get_settings(), "suppression_answer_mode", "enforce")
    await _block("email", "ada@example.com")
    answer = json.dumps({"data": {"email": "ada@example.com", "first_name": "Ada"}}).encode()
    await add(row(org, answer=answer, endpoint_id="hunter.people.email.find", provider="hunter"))
    bucket.objects[call_name(org, REF)] = pack(frame(org, answer=answer, endpoint_id="hunter.people.email.find"))
    shown = await result(clients)
    assert shown["stored"] is False and shown["note"].startswith("withheld:") and "ada@example.com" not in str(shown)


async def test_an_answer_that_was_left_out_says_so_and_keeps_the_question(clients, org, bucket):
    await add(row(org))
    bucket.objects[call_name(org, REF)] = pack(frame(org, answer=Body.omitted(ANSWER), request=Body.unread()))
    shown = await result(clients)
    assert shown["stored"] is False and shown["note"].startswith("hash-only:")
    assert shown["request"]["body_omitted"] == {"sha256": None, "size_bytes": None}
    assert (shown["response"]["body_text"], shown["response"]["size_bytes"]) == (None, len(ANSWER))


@pytest.mark.parametrize("age, says", [(timedelta(minutes=9), "not stored yet:"), (OLD, "expired:")])
async def test_a_call_that_is_nowhere_never_shows_the_archives_copy(clients, org, bucket, age, says):
    """The tables hold the very same answer: another call's, which its own team may erase."""
    await in_old_tables()
    await add(row(org, age=age))
    shown = await result(clients)
    assert (shown["stored"], shown["response"]) == (False, None) and shown["note"].startswith(says)
    async with session_maker() as db:
        await db.execute(update(CallRecord).values(request_text=None))
        await db.commit()
    assert (await result(clients))["stored"] is True


async def test_storage_that_fails_asks_to_try_again(clients, org, bucket):
    async def fail():
        raise ObjectStoreError("upstream_error")
    bucket.before = fail
    await add(row(org))
    shown = await result(clients)
    assert shown["stored"] is False and shown["note"].startswith("unreachable:") and "try again" in shown["note"]


async def test_another_team_and_an_erased_row_lead_to_no_object(clients, org, bucket):
    await add(row(org, request_text=None, archive_key_hash=None, archive_content_hash=None))
    bucket.objects[call_name(org, REF)] = pack(frame(org))
    assert (await result(clients))["stored"] is False and bucket.asked == []


def routed(org_id: int, **child) -> list[CallRecord]:
    return [row(org_id, f"{REF}:r0", **child),
            row(org_id, endpoint_id="treg.people.search", provider="treg", credential_tier="routed", request_text=None,
                archive_key_hash=None, archive_content_hash=None, served_call_ref=f"{REF}:r0",
                served_content_hash=archive.content_hash(ANSWER))]


async def test_a_routed_result_reads_the_object_of_the_child_that_answered(clients, org, bucket):
    await add(*routed(org))
    bucket.objects[call_name(org, f"{REF}:r0")] = pack(frame(org, f"{REF}:r0"))
    shown = await result(clients)
    assert shown["stored"] is True and shown["served_call_ref"] == f"{REF}:r0"
    assert shown["response"]["body_text"] == ANSWER.decode()
    assert [c["has_result"] for c in shown["children"]] == [True] and MARKER not in str(shown["children"])
    bucket.objects.clear()
    assert (await result(clients))["note"].startswith("expired: the served child's")


async def test_a_routed_result_is_not_another_answer_than_the_one_delivered(clients, org, bucket):
    other = b'{"another":"answer"}'
    await add(*routed(org, answer=other))
    bucket.objects[call_name(org, f"{REF}:r0")] = pack(frame(org, f"{REF}:r0", answer=other))
    shown = await result(clients)
    assert shown["stored"] is False and "another" not in str(shown["response"])


@needs_clickhouse
@pytest.mark.parametrize("asks", [True, False], ids=["with-the-setting", "without"])
async def test_an_old_call_is_read_from_its_object(clients, org, ch, text_column, bucket, monkeypatch, asks):
    """Its row is in ClickHouse only. Without the setting it looks like a call of the old way."""
    from treg.models import Org
    async with session_maker() as db:
        await db.execute(update(Org).values(created_at=LINE - timedelta(days=9)))
        await db.commit()
    monkeypatch.setattr(get_settings(), "old_calls_request_text", asks)
    made = call(org, -60, id=5, call_ref=REF, credential_tier="platform", archive_key_hash="k",
                endpoint_id="apollo.people.search",
                archive_content_hash=archive.content_hash(ANSWER))
    _insert(ch, [{**{c: getattr(made, c) for c in COPIED[:-1]}, "cached": False, "budget_dim": "", "budget_val": "",
                  "client": "", "request_text": ""}], LINE)
    bucket.objects[call_name(org, REF)] = pack(frame(org))
    for name in (REF, "5"):
        assert (await result(clients, name))["stored"] is asks



# --- staff ----------------------------------------------------------------------------------------

STAFF = {"X-Treg-Token": "ADM-TOKEN"}


@pytest.fixture
def staff(monkeypatch):
    monkeypatch.setattr(get_settings(), "admin_token", "ADM-TOKEN")


def _no_api_pool(monkeypatch) -> None:
    """The API pool is for customers: a staff read that takes from it fails here."""
    from treg.application import old_calls

    def refused():
        raise AssertionError("a staff read used the API pool")
    monkeypatch.setattr(old_calls, "session_maker", refused)
    monkeypatch.setattr(call_objects.read, "__kwdefaults__", {"session_factory": refused})


async def test_staff_read_a_call_by_its_row_with_tregs_key_masked(clients, org, bucket, staff, monkeypatch, connections_held_here):
    from treg.application import call_history
    from treg.application.call.evidence import AnswerMask
    monkeypatch.setattr(call_history, "platform_answer_mask", lambda provider: AnswerMask(["TREG-OWN-KEY"]))
    answer = b'{"next":"/p?token=TREG-OWN-KEY"}'
    await add(row(org, id=41, answer=answer), row(org, "plain", id=42, request_text=None))
    bucket.objects[call_name(org, REF)] = pack(frame(org, answer=answer))
    held = []

    async def look():
        held.append(connections_held_here())
    bucket.before = look
    _no_api_pool(monkeypatch)
    url = f"/admin/archive/call?org_id={org}&id="
    assert (await clients.get(url + "41")).status_code == 403
    got = (await clients.get(url + "41", headers=STAFF)).json()
    assert got["stored"] is True and got["call_ref"] == REF and held == [0]
    assert got["request"]["body_text"] == '{"q":1}' and got["response"]["body_text"] == '{"next":"/p?token=***"}'
    for missing in (url + "42", url + "43", f"/admin/archive/call?org_id={org + 1}&id=41"):
        assert (await clients.get(missing, headers=STAFF)).status_code == 404


async def test_staff_are_told_what_cannot_be_shown_as_text(clients, org, bucket, staff):
    image = b"\x89PNG\xff"
    await add(row(org, id=41, answer=image))
    bucket.objects[call_name(org, REF)] = pack(frame(org, answer=image, request=b"\xff\xfe"))
    got = (await clients.get(f"/admin/archive/call?org_id={org}&id=41", headers=STAFF)).json()
    assert got["stored"] is True and got["response"]["body_text"] is None and got["request"]["body_text"] is None
    assert "request is not UTF-8" in got["note"] and "answer is not UTF-8" in got["note"]


async def test_staff_are_told_why_there_is_no_answer(clients, org, bucket, staff):
    await add(row(org, id=41), row(org, "f" * 32, id=42, age=timedelta(0)))
    url = f"/admin/archive/call?org_id={org}&id="

    async def note(row_id):
        got = (await clients.get(f"{url}{row_id}", headers=STAFF)).json()
        assert got["stored"] is False and got["response"] is None
        return got["note"]
    assert "no longer on file" in await note(41)
    assert "no longer on file" not in await note(42)   # its upload may still be under way

    async def fail():
        raise ObjectStoreError("access_denied")
    bucket.before = fail
    assert "no longer on file" not in await note(41)


@needs_clickhouse
async def test_staff_read_a_call_whose_row_is_in_clickhouse_only(clients, org, ch, text_column, bucket, staff, monkeypatch):
    from treg.models import Org
    async with session_maker() as db:
        await db.execute(update(Org).values(created_at=LINE - timedelta(days=9)))
        await db.commit()
    monkeypatch.setattr(get_settings(), "old_calls_request_text", True)
    made = call(org, -60, id=5, call_ref=REF, credential_tier="platform", archive_key_hash="k",
                endpoint_id="apollo.people.search", archive_content_hash=archive.content_hash(ANSWER))
    _insert(ch, [{**{c: getattr(made, c) for c in COPIED[:-1]}, "cached": False, "budget_dim": "", "budget_val": "",
                  "client": "", "request_text": ""}], LINE)
    bucket.objects[call_name(org, REF)] = pack(frame(org))
    _no_api_pool(monkeypatch)
    got = (await clients.get(f"/admin/archive/call?org_id={org}&id=5", headers=STAFF)).json()
    assert got["stored"] is True and got["response"]["body_text"] == ANSWER.decode()


# --- the other readers ----------------------------------------------------------------------------


async def test_a_review_is_judged_by_the_object_and_waits_while_there_is_none(clients, org, bucket):
    await in_old_tables()
    await add(row(org), CallReview(org_id=org, user_email="a@example.test", call_id=REF, endpoint_id="apollo.people.search",
                                   usefulness="partly", reason="why", primary_code="WRONG", codebook_version="1"))
    async with session_maker() as db:
        review = (await db.execute(select(CallReview))).scalar_one()
    assert (await review_answers.answer_of(review)).state == "unreadable"
    bucket.objects[call_name(org, REF)] = pack(frame(org))
    answer = await review_answers.answer_of(review)
    assert answer.state == "read" and answer.found["response"]["body_text"] == ANSWER.decode()
    assert answer.found["request"]["body_text"] == '{"q":1}'


async def test_evidence_comes_from_the_object_or_the_tables_never_from_the_other(clients, org, bucket):
    refs = {n: f"{n}" * 32 for n in "abcde"}
    await in_old_tables()
    await add(*(row(org, ref, request_text=None if n == "e" else MARKER) for n, ref in refs.items()))
    left_out = {"a": {}, "b": {"answer": Body.omitted(ANSWER)}, "c": {"request": Body.omitted(b"{}")}}
    for n, parts in left_out.items():
        bucket.objects[call_name(org, refs[n])] = pack(frame(org, refs[n], **parts))
    async with session_maker() as db:
        records = (await db.execute(select(CallRecord).where(CallRecord.org_id == org))).scalars().all()
    found = await arena_insights._evidence(records)
    named = {r.call_ref[0]: found.get(r.id) for r in records}
    asked = ({"q": MARKER}, {"q": 1})
    assert named == {"a": (*asked, json.loads(ANSWER)), "b": (*asked, None), "c": None, "d": None,
                     "e": ({}, {}, json.loads(ANSWER))}


@pytest.mark.parametrize("marker", [MARKER, None], ids=["object", "tables"])
async def test_a_call_erased_after_the_batch_was_read_gives_no_evidence(clients, org, bucket, marker):
    """Another call's copy of the same question and answer is still in the tables."""
    await in_old_tables()
    await add(row(org, request_text=marker))
    bucket.objects[call_name(org, REF)] = pack(frame(org))
    async with session_maker() as db:
        records = (await db.execute(select(CallRecord).where(CallRecord.org_id == org))).scalars().all()
        db.expunge_all()
    assert len(await arena_insights._evidence(records)) == 1
    async with session_maker() as db:
        await evidence_retention.erase_for_calls(db, org, evidence=[], unlink=[REF], trim=[REF])
        await db.commit()
    assert await arena_insights._evidence(records) == {}


async def test_a_batch_does_not_hold_the_frames_it_has_read(clients, org, bucket, monkeypatch):
    refs = [f"{n:032x}" for n in range(1, 41)]
    await add(*(row(org, ref) for ref in refs))
    bucket.objects |= {call_name(org, ref): pack(frame(org, ref)) for ref in refs}
    held, most = [], 0

    async def watched(*args, real=call_objects.read, **kwargs):
        nonlocal most
        found = await real(*args, **kwargs)
        held.append(weakref.ref(found))
        most = max(most, sum(frame() is not None for frame in held))
        return found
    monkeypatch.setattr(call_objects, "read", watched)
    async with session_maker() as db:
        records = (await db.execute(select(CallRecord).where(CallRecord.org_id == org))).scalars().all()
    assert len(await arena_insights._evidence(records)) == 40 and most <= 9


async def test_unreachable_storage_leaves_the_other_evidence(clients, org, bucket):
    async def fail():
        raise ObjectStoreError("timeout")
    bucket.before = fail
    await in_old_tables()
    await add(row(org), row(org, "e" * 32, request_text=None))
    async with session_maker() as db:
        records = (await db.execute(select(CallRecord).where(CallRecord.org_id == org))).scalars().all()
    assert [json.loads(ANSWER)] == [answer for _, _, answer in (await arena_insights._evidence(records)).values()]


async def test_a_retry_answer_is_kept_while_the_call_is_in_an_object(clients, platform_on):
    """The archive has the very same bytes, but another call put them there and can take them away."""
    row_id = await _seed_answer(clients, "retry", body=ANSWER)
    await _link(row_id, call_ref=REF, archived=ANSWER)
    async with session_maker() as db:
        await db.execute(update(CallRecord).where(CallRecord.call_ref == REF).values(request_text=""))
        await db.commit()
    assert (await idempotency.trim_archived_answers(pause_s=0)).trimmed == 0
    async with session_maker() as db:
        assert (await db.get(IdempotentCall, row_id)).response_body == ANSWER
        await db.execute(update(CallRecord).where(CallRecord.call_ref == REF).values(request_text=None))
        await db.commit()
    assert (await idempotency.trim_archived_answers(pause_s=0)).trimmed == 1
