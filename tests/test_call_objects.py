"""Reading a call whose record is one object (`request_text` is not NULL): where it is looked for, what
each finding says to a customer, and that no reader falls back to the archive's tables."""

from __future__ import annotations

import asyncio
import time
from datetime import timedelta

import pytest

from treg import archive
from treg.application import call_objects
from treg.call_frames import MAX_ANSWER_BYTES, Body, Frame, pack
from treg.config import get_settings
from treg.domain.governance import call_object_jobs as jobs
from treg.infra import object_store
from treg.infra.db import session_maker
from treg.infra.object_store import ObjectStoreError, call_name
from treg.models import CallRecord
from treg.timeutil import utcnow_naive
from test_marketplace_call import _seed_answer, platform_on  # noqa: F401
from test_old_calls import (  # noqa: F401
    COPIED, LINE, _admin, _insert, call, ch, clickhouse_login, needs_clickhouse)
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
                               "endpoint_id": "apollo.people.search", "key_hash": "k", **facts},
                 request if isinstance(request, Body) else Body.kept(request),
                 answer if isinstance(answer, Body) else Body.kept(answer))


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


def read(org_id: int, answer: bytes = ANSWER):
    return call_objects.read(row(org_id, answer=answer))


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
    bucket.objects[call_name(org, REF)] = pack(frame(org))
    held = []

    async def look():
        held.append(connections_held_here())
    bucket.before = look
    assert await read(org) is not None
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
], ids=["damaged", "another-team", "another-call", "another-answer", "facts-missing", "another-endpoint",
        "another-question"])
async def test_an_object_that_is_not_this_rows_is_never_shown_or_logged(clients, org, bucket, caplog, stored):
    bucket.objects[call_name(org, REF)] = stored(org)
    assert await read(org) is None
    assert "call object cannot be used" in caplog.text and MARKER not in caplog.text
