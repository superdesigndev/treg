"""Calls kept as one object each: which ones, what their row and their object hold, and what happens to
them when storage, the database or an erasure gets in the way."""

from __future__ import annotations

import asyncio
import json
import logging
import random
from collections import Counter
from datetime import timedelta

import pytest
from sqlalchemy import delete, event, func, select, text

from conftest import seed_teams
from treg import archive, audit, bootstrap
from treg.application import call_object_worker, call_object_writer as writer, call_objects
from treg.application.call import service as call_service
from treg.call_frames import unpack
from treg.config import Settings, get_settings
from treg.domain.catalog import store as catalog_store
from treg.domain.governance import call_object_cutoffs
from treg.infra import db as infra_db
from treg.infra.db import session_maker
from treg.infra.object_store import ObjectStoreError, call_name
from treg.models import ArchiveEndpointStat, ArchiveKey, ArchiveKeyOrg, ArchiveSnapshot, CallObjectPending, CallRecord
from treg.timeutil import utcnow_naive
from test_call_object_worker import Bucket as Storage
from test_marketplace_call import EP, _fake_relay, platform_on  # noqa: F401
from test_route_confirm import _hunter
from test_route_verify import ASK, FIND, _relay, verifiers_on  # noqa: F401
from test_route_served_child import TOMBA_MISS

REF = "0123456789abcdef0123456789abcdef"
MARKER = "asked-by-a-customer"
ANSWER = b'{"name":"kept in an object"}'
BUCKET_SETTINGS = {"endpoint": "https://" + "a" * 32 + ".r2.cloudflarestorage.com", "bucket": "treg-dev",
                   "access_key_id": "test-access", "secret_access_key": "test-secret"}


class Bucket(Storage):
    """`fails`: what the next uploads raise, `None` for one that works; `always` once those are used up."""

    def __init__(self):
        super().__init__()
        self.fails: list[Exception | None] = []
        self.always: Exception | None = None
        self.tried = 0

    async def create_call(self, name, body):
        self.tried += 1
        if (failure := self.fails.pop(0) if self.fails else self.always) is not None:
            raise failure
        await super().create_call(name, body)


@pytest.fixture(autouse=True)
def fresh(monkeypatch):
    """The writer as a process starts with it."""
    for name in ("outcomes", "failures"):
        monkeypatch.setattr(writer, name, Counter())
    monkeypatch.setattr(writer, "_upload_ms", {"n": 0, "sum": 0.0, "max": 0.0})
    monkeypatch.setattr(writer, "_pause", writer._Pause())
    monkeypatch.setattr(writer, "_room", writer._Room())
    for name, value in BUCKET_SETTINGS.items():
        monkeypatch.setattr(get_settings(), f"archive_object_store_{name}", value)


@pytest.fixture
async def bucket():
    call_objects.use_store(made := Bucket())
    yield made
    await writer.drain()
    call_objects.use_store(None)


@pytest.fixture
async def team(clients):
    await seed_teams(1)
    return 1


def setting(monkeypatch, **values) -> None:
    for name, value in values.items():
        monkeypatch.setattr(get_settings(), name, value)


@pytest.fixture
def objects_on(platform_on, monkeypatch, bucket):
    setting(monkeypatch, archive_mode="serve", archive_serve_endpoints="", call_store_endpoints=EP)
    monkeypatch.setattr(call_service, "relay", _fake_relay(200, ANSWER))
    return bucket


async def settled() -> None:
    await audit.drain()
    await writer.drain()
    await archive.drain()


async def rows(*where) -> list[CallRecord]:
    from sqlalchemy.orm import undefer
    async with session_maker() as db:
        return list((await db.execute(select(CallRecord).options(undefer(CallRecord.request_text))
                                      .where(*where).order_by(CallRecord.id))).scalars())


async def in_old_tables() -> dict[str, int]:
    async with session_maker() as db:
        return {model.__name__: n for model in (ArchiveKey, ArchiveSnapshot, ArchiveKeyOrg, ArchiveEndpointStat)
                if (n := (await db.execute(select(func.count()).select_from(model))).scalar_one())}


async def pending() -> dict[str, str]:
    async with session_maker() as db:
        return {row.call_ref: row.action for row in (await db.execute(select(CallObjectPending))).scalars()}


def record(n: int = 0, **fields) -> str | None:
    return writer.record(**{**dict(
        org_id=1, call_ref=f"{REF}:r{n}", called_at=utcnow_naive(), endpoint_id=EP, key_hash="k", method="POST",
        url=f"https://api.example.test/find?q={MARKER}", status_code=200, media_type="application/json",
        request=b'{"q":1}', answer=ANSWER), **fields})


# --- a call, from the request to the reader ---------------------------------------------------------


async def test_a_metered_call_is_one_object_and_nothing_in_the_archives_tables(clients, objects_on):
    r = await clients.get(f"/call/{EP}?aweme_id=7&count=5")
    assert r.status_code == 200 and r.content == ANSWER and int(r.headers["X-Treg-Cost-Micro"]) > 0
    await settled()
    [row] = await rows()
    assert row.request_text == "aweme_id=7&count=5"
    assert await in_old_tables() == {}
    [(name, (data, _))] = objects_on.objects.items()
    assert name == call_name(row.org_id, row.call_ref) and await pending() == {}
    frame = unpack(data, org_id=row.org_id, call_ref=row.call_ref)
    assert (frame.answer.sha256, frame.facts["key_hash"]) == (row.archive_content_hash, row.archive_key_hash)
    assert writer.counts()["outcomes"] == {"uploaded": 1, "erased_after": 0}
    result = (await clients.get(f"/calls/{row.call_ref}/result")).json()
    assert result["stored"] and result["response"]["body_text"] == ANSWER.decode()
    assert result["request"]["url"].endswith("?aweme_id=7&count=5")


async def test_the_hashes_on_the_row_are_those_of_the_old_way(clients, objects_on, monkeypatch):
    url = f"/call/{EP}?aweme_id=7&count=5"
    await clients.get(url)
    setting(monkeypatch, call_store_endpoints="")
    await clients.get(url)
    await settled()
    new, old = await rows()
    assert (new.request_text is None, old.request_text) == (False, None)
    assert (new.archive_key_hash, new.archive_content_hash) == (old.archive_key_hash, old.archive_content_hash)
    assert (await in_old_tables())["ArchiveSnapshot"] == 1 and len(objects_on.objects) == 1


async def test_an_own_key_answer_is_kept_too(clients, objects_on):
    assert (await clients.post("/secrets", json={"name": "tikhub", "value": "MKKEY"})).status_code == 200
    r = await clients.get(f"/call/{EP}?aweme_id=7&count=5")
    assert r.content == ANSWER and "X-Treg-Cost-Micro" not in r.headers
    await settled()
    assert [row.request_text for row in await rows()] == ["aweme_id=7&count=5"]
    assert len(objects_on.objects) == 1 and await in_old_tables() == {}


async def test_a_failed_call_and_a_team_outside_the_archive_leave_no_object(clients, objects_on, monkeypatch):
    monkeypatch.setattr(call_service, "relay", _fake_relay(500, b'{"error":"no"}'))
    await clients.get(f"/call/{EP}?aweme_id=7&count=5")
    monkeypatch.setattr(call_service, "relay", _fake_relay(200, ANSWER))
    async with session_maker() as db:
        from treg.models import Org
        for org in (await db.execute(select(Org))).scalars():
            org.archive_opt_out_at = utcnow_naive()
        await db.commit()
    await clients.get(f"/call/{EP}?aweme_id=7&count=5")
    await settled()
    assert [row.request_text for row in await rows()] == [None, None] and objects_on.objects == {}


async def test_each_child_of_a_routed_call_goes_its_own_way(clients, verifiers_on, bucket, monkeypatch):
    monkeypatch.setattr(call_service, "relay", _relay(
        {"tomba": [TOMBA_MISS, TOMBA_MISS], "hunter": [_hunter("a@example.test"), _hunter("a@example.test")]}, []))
    setting(monkeypatch, archive_mode="shadow", archive_serve_endpoints="")
    assert (await clients.post(f"/call/{FIND}", json=ASK)).status_code == 200
    await settled()
    [tomba, hunter] = await rows(CallRecord.call_ref.contains(":r"))
    setting(monkeypatch, call_store_endpoints=hunter.endpoint_id)
    before = await in_old_tables()
    r = await clients.post(f"/call/{FIND}", json=ASK, headers={"Cache-Control": "no-cache"})
    assert r.status_code == 200
    await settled()
    made = await rows(CallRecord.call_ref.startswith(r.headers["X-Treg-Call-Id"]))
    assert {row.endpoint_id: row.request_text is not None for row in made if ":r" in row.call_ref} == {
        tomba.endpoint_id: False, hunter.endpoint_id: True}
    assert [row.request_text for row in made if ":" not in row.call_ref] == [None]
    [name] = bucket.objects
    assert name.endswith(":r1") and before["ArchiveKey"] == (await in_old_tables())["ArchiveKey"]


async def test_the_way_is_decided_once_per_call(clients, objects_on, monkeypatch):
    real = _fake_relay(200, ANSWER)

    async def switched_off_meanwhile(*args, **kwargs):
        setting(monkeypatch, call_store_endpoints="", archive_serve_endpoints="*")
        return await real(*args, **kwargs)
    monkeypatch.setattr(call_service, "relay", switched_off_meanwhile)
    await clients.get(f"/call/{EP}?aweme_id=7&count=5")
    await settled()
    assert [row.request_text for row in await rows()] == ["aweme_id=7&count=5"]
    assert len(objects_on.objects) == 1 and await in_old_tables() == {}


async def test_a_call_over_the_budget_has_a_row_that_does_not_promise_an_object(clients, objects_on, monkeypatch):
    monkeypatch.setattr(writer, "MAX_WAITING", 0)
    assert (await clients.get(f"/call/{EP}?aweme_id=7&count=5")).status_code == 200
    await settled()
    [row] = await rows()
    assert row.request_text is None and row.archive_content_hash and objects_on.objects == {}
    assert writer.counts()["outcomes"] == {"shed": 1}


async def test_a_call_whose_row_is_shed_loses_its_object_too(clients, objects_on, monkeypatch):
    monkeypatch.setattr(audit, "_MAX_PENDING", 0)
    await clients.get(f"/call/{EP}?aweme_id=7&count=5")
    await writer.drain()
    assert len(objects_on.objects) == 1
    monkeypatch.setattr(audit, "_MAX_PENDING", 5000)
    await settled()
    assert await rows() == []
    await call_object_worker.run(max_seconds=30)
    assert objects_on.objects == {}


# --- which endpoints --------------------------------------------------------------------------------


@pytest.mark.parametrize(("mode", "store", "served", "expected"), [
    ("serve", "", "", False),
    ("serve", EP, "", True),
    ("shadow", f" {EP} , x", "", True),
    ("off", EP, "", False),
    ("serve", "*", "other.endpoint", True),
    ("serve", "*", "*", False),
    ("shadow", EP, "*", False),
    ("serve", EP, EP, False),
    ("serve", "capability:{family}", "", True),
    ("serve", "capability:{family}", "capability:{family}", False),
    ("serve", "capability:", "", False),
])
def test_which_endpoints_are_kept_as_objects(monkeypatch, mode, store, served, expected):
    family = catalog_store.load().by_id[EP]["capability"].split(".")[0] + "."
    setting(monkeypatch, archive_mode=mode, call_store_endpoints=store.format(family=family),
            archive_serve_endpoints=served.format(family=family))
    assert writer.selected(EP) is expected


def test_the_setting_is_off_by_default(monkeypatch):
    monkeypatch.delenv("TREG_CALL_STORE_ENDPOINTS", raising=False)
    from treg.config import Settings
    assert Settings(_env_file=None).call_store_endpoints == ""


async def test_startup_refuses_the_setting_without_what_it_needs(monkeypatch):
    setting(monkeypatch, call_store_endpoints=EP, archive_mode="serve", archive_serve_endpoints="")
    writer.validate_configuration()
    setting(monkeypatch, old_calls_url="https://old.example.test", old_calls_request_text=False)
    app = bootstrap.create_app("control")
    with pytest.raises(RuntimeError, match="TREG_OLD_CALLS_REQUEST_TEXT"):
        async with app.router.lifespan_context(app):
            pass
    setting(monkeypatch, old_calls_request_text=True)
    writer.validate_configuration()
    setting(monkeypatch, archive_object_store_bucket="")
    with pytest.raises(RuntimeError, match="ARCHIVE_OBJECT_STORE"):
        writer.validate_configuration()
    setting(monkeypatch, call_store_endpoints="")
    writer.validate_configuration()


@pytest.mark.parametrize(("served", "level", "said"), [("*", "WARNING", "calls of 0 endpoint(s)"),
                                                       ("", "INFO", "calls of 1 endpoint(s)")])
def test_startup_says_how_many_endpoints_the_setting_reaches(monkeypatch, caplog, served, level, said):
    caplog.set_level(logging.INFO, logger="treg.call_objects")
    setting(monkeypatch, call_store_endpoints=EP, archive_mode="serve", archive_serve_endpoints=served)
    writer.validate_configuration()
    [line] = caplog.records
    assert line.levelname == level and said in line.getMessage()


# --- the request on the row -------------------------------------------------------------------------


@pytest.mark.parametrize(("url", "body", "expected"), [
    ("https://h/p", b"", ""),
    ("https://h/p?q=a%40b", b"", "q=a%40b"),
    ("https://h/p", b'{"q":1}', '{"q":1}'),
    ("https://h/p?q=1", b"b\0c", "q=1\nbc"),
    ("https://h/p", b"\xff", "\ufffd"),
])
def test_the_text_is_the_query_and_the_body(url, body, expected):
    assert writer.request_text(url, body) == expected


@pytest.mark.parametrize("body", [b"a" * (writer.TEXT_BYTES + 1), "\u00e9".encode() * writer.TEXT_BYTES,
                                  b"\xff" * writer.TEXT_BYTES, b"\0" * 5 * writer.TEXT_BYTES + b"end"])
def test_a_cut_text_says_so_and_splits_no_character(body):
    text = writer.request_text("https://h/p", body)
    assert text.endswith(call_objects.CUT) and len(text.encode()) <= writer.TEXT_BYTES
    assert set(text.removesuffix(call_objects.CUT)) <= {"a", "\u00e9", "\ufffd"}


def test_a_text_of_just_the_bound_is_whole():
    assert writer.request_text("https://h/p", b"a" * writer.TEXT_BYTES) == "a" * writer.TEXT_BYTES


async def test_what_may_not_be_kept_leaves_its_hash(team, bucket, monkeypatch):
    setting(monkeypatch, archive_max_body_bytes=4)
    record(request=b"x" * (1024 * 1024 + 1))
    await writer.drain()
    frame = unpack(bucket.objects[call_name(1, f"{REF}:r0")][0], org_id=1, call_ref=f"{REF}:r0")
    assert (frame.answer.data, frame.answer.sha256) == (None, archive.content_hash(ANSWER))
    assert (frame.request.data, frame.request.size) == (None, 1024 * 1024 + 1)


# --- budgets ----------------------------------------------------------------------------------------


async def test_what_waits_is_bounded_by_count_and_by_bytes_and_given_back(team, bucket, monkeypatch):
    monkeypatch.setattr(writer, "MAX_WAITING", 2)
    assert [record(n) is not None for n in range(3)] == [True, True, False]
    assert writer.counts()["waiting"] == 2 and writer.counts()["waiting_bytes"] > 2 * len(ANSWER)
    await writer.drain()
    assert (writer.counts()["waiting"], writer.counts()["waiting_bytes"]) == (0, 0)
    monkeypatch.setattr(writer, "MAX_WAITING_BYTES", 10_000)
    assert record(3, answer=b"x" * 9_000) is None and record(4) is not None
    await writer.drain()
    assert writer.counts()["outcomes"] == {"shed": 2, "uploaded": 3, "erased_after": 0}


async def test_a_call_with_no_usable_reference_is_not_kept_and_raises_nothing(team, bucket):
    assert record(call_ref="") is None and record(call_ref="../x") is None
    assert writer.counts()["outcomes"] == {"refused": 2} and writer.counts()["waiting"] == 0


async def test_uploads_at_once_are_bounded_and_hold_no_database_connection(team, bucket):
    held, uploading, most = Counter(), 0, 0

    def checkout(connection, record, proxy):
        record.info["writer_test_owner"] = asyncio.current_task()
        held[asyncio.current_task()] += 1

    def checkin(connection, record):
        held[record.info.pop("writer_test_owner", None)] -= 1

    async def during(step):
        nonlocal uploading, most
        assert held[asyncio.current_task()] == 0
        uploading += 1
        most = max(most, uploading)
        await asyncio.sleep(0.01)
        uploading -= 1
    bucket.during = during
    engines = {engine.sync_engine for engine in infra_db._engines}
    for engine in engines:
        event.listen(engine, "checkout", checkout)
        event.listen(engine, "checkin", checkin)
    try:
        for n in range(30):
            record(n)
        await writer.drain()
    finally:
        for engine in engines:
            event.remove(engine, "checkout", checkout)
            event.remove(engine, "checkin", checkin)
    assert len(bucket.objects) == 30 and most == writer.UPLOADS_AT_ONCE


# --- storage fails ----------------------------------------------------------------------------------


async def test_a_failed_attempt_is_made_once_more(team, bucket):
    bucket.fails = [ObjectStoreError("upstream_error")]
    record()
    await writer.drain()
    assert (bucket.tried, len(bucket.objects), await pending()) == (2, 1, {})


@pytest.mark.parametrize(("reason", "tries"), [("timeout", 2), ("rate_limited", 2), ("permission_denied", 1),
                                               ("conflict", 1)])
async def test_a_call_that_cannot_be_uploaded_is_left_to_the_worker(team, bucket, reason, tries):
    bucket.always = ObjectStoreError(reason)
    record()
    await writer.drain()
    assert bucket.tried == tries and await pending() == {f"{REF}:r0": "put"}
    assert writer.counts()["outcomes"] == {"queued": 1} and writer.counts()["failures"] == {reason: 1}
    bucket.always = None
    assert (await call_object_worker.run(max_seconds=30))["uploaded"] == 1
    assert list(bucket.objects) == [call_name(1, f"{REF}:r0")]


async def test_an_upload_that_was_stored_after_all_is_no_conflict_for_the_worker(team, bucket):
    async def stored_but_not_answered(step):
        raise ObjectStoreError("timeout")
    real = bucket.create_call

    async def create(name, body):
        await real(name, body)
        raise ObjectStoreError("timeout")
    bucket.create_call = create
    record()
    await writer.drain()
    bucket.create_call = real
    done = await call_object_worker.run(max_seconds=30)
    assert (done["uploaded"], done["open"]["parked"]) == (1, 0)


async def test_storage_that_hangs_is_given_up(team, bucket, monkeypatch):
    monkeypatch.setattr(writer, "_ATTEMPT_S", 0.02)

    async def hangs(step):
        await asyncio.sleep(60)
    bucket.during = hangs
    record()
    await writer.drain()
    assert writer.counts()["failures"] == {"timeout": 1} and await pending() == {f"{REF}:r0": "put"}


async def test_without_a_place_to_upload_a_call_goes_to_the_queue_in_time(team, bucket, monkeypatch):
    monkeypatch.setattr(writer, "UPLOADS_AT_ONCE", 1)
    monkeypatch.setattr(writer, "_gates", None)
    monkeypatch.setattr(writer, "_WAIT_S", 0.05)

    async def slow(step):
        await asyncio.sleep(0.5)
    bucket.during = slow
    record(0)
    record(1)
    await writer.drain()
    assert await pending() == {f"{REF}:r1": "put"} and writer.counts()["failures"] == {"no_place": 1}


class Clock:
    def __init__(self, monkeypatch):
        self.now = 1000.0
        monkeypatch.setattr(writer, "time", self)

    def monotonic(self) -> float:
        return self.now


async def test_storage_that_keeps_failing_is_left_alone_and_found_again_under_traffic(team, bucket, monkeypatch):
    """Traffic never stops: one call each second. The pause ends when it said, and not later because of the
    calls it turned away."""
    monkeypatch.setattr(writer, "_DRAIN_UPLOADS_S", 1e9)
    clock = Clock(monkeypatch)
    bucket.always = ObjectStoreError("permission_denied")

    async def one(n: int) -> bool:
        before = bucket.tried
        record(n)
        while writer._pending:
            await asyncio.wait(set(writer._pending))
        clock.now += 1
        return bucket.tried > before
    tried = [n for n in range(100) if await one(n)]
    first = list(range(writer.PAUSE_AFTER))
    # The pause starts with the last of these failures, and each try that fails begins another one.
    assert tried == first + [first[-1] + 30, first[-1] + 60, first[-1] + 90]
    bucket.always = None
    tried = [n for n in range(100, 140) if await one(n)]
    assert tried == list(range(first[-1] + 120, 140))
    assert not writer.counts()["paused"] and len(bucket.objects) == len(tried)
    assert len(await pending()) == 140 - len(tried)      # and none was lost


async def test_one_upload_tries_while_the_others_wait_for_its_answer(team, bucket, monkeypatch):
    clock = Clock(monkeypatch)
    pause = writer._Pause()
    for _ in range(writer.PAUSE_AFTER):
        assert pause.enter() == "upload"
        pause.broke("upload")
    assert pause.enter() == "skip"
    pause.broke("upload")               # one that began before the pause
    clock.now += writer.PAUSE_S
    assert [pause.enter(), pause.enter()] == ["try", "skip"]
    pause.broke("try")
    assert pause.enter() == "skip"
    clock.now += writer.PAUSE_S
    assert pause.enter() == "try"
    pause.worked()
    assert [pause.enter(), pause.enter()] == ["upload", "upload"]


async def test_a_pause_that_is_over_is_not_reported_though_no_call_came(team, bucket, monkeypatch):
    clock = Clock(monkeypatch)
    for _ in range(writer.PAUSE_AFTER):
        writer._pause.broke("upload")
    assert writer.counts()["paused"]
    clock.now += writer.PAUSE_S
    assert not writer.counts()["paused"]


async def test_failures_count_only_in_a_row(team, bucket):
    bucket.fails = ([ObjectStoreError("permission_denied")] * (writer.PAUSE_AFTER - 1) + [None]) * 2
    for n in range(2 * writer.PAUSE_AFTER):
        record(n)
        while writer._pending:
            await asyncio.wait(set(writer._pending))
    assert not writer.counts()["paused"] and len(bucket.objects) == 2


# --- the database fails -----------------------------------------------------------------------------


async def test_a_call_that_neither_takes_is_lost_and_its_request_not_logged(team, bucket, monkeypatch, caplog):
    bucket.always = ObjectStoreError("permission_denied")

    async def refuses(db, **fields):
        raise RuntimeError(f"no room for {fields}")
    monkeypatch.setattr(writer.call_object_jobs, "queue_put", refuses)
    record()
    await writer.drain()
    assert writer.counts()["outcomes"] == {"lost": 1} and writer.counts()["waiting"] == 0
    assert "a call object is lost: RuntimeError" in caplog.text and MARKER not in caplog.text


async def test_calls_left_to_the_worker_take_one_connection_at_a_time_and_not_for_ever(team, bucket, monkeypatch):
    bucket.always = ObjectStoreError("permission_denied")
    monkeypatch.setattr(writer, "_HAND_OVER_S", 0.3)
    inside = most = 0

    async def stuck(db, **fields):
        nonlocal inside, most
        inside += 1
        most = max(most, inside)
        try:
            await asyncio.sleep(60)
        finally:
            inside -= 1
    monkeypatch.setattr(writer.call_object_jobs, "queue_put", stuck)
    for n in range(20):
        record(n)
    await asyncio.wait_for(writer.drain(), timeout=10)
    assert most == 1 and writer.counts()["outcomes"] == {"lost": 20}


async def test_a_full_queue_takes_no_more_and_takes_again_once_it_was_emptied(team, bucket, monkeypatch, caplog):
    """Storage stays down and traffic goes on. What the table's file keeps after an outage must not keep it closed."""
    clock, looks, real = Clock(monkeypatch), [], writer.call_object_jobs.holds_more_than
    monkeypatch.setattr(writer, "PAUSE_AFTER", 1000)
    setting(monkeypatch, call_store_queue_max_bytes=100_000)
    bucket.always = ObjectStoreError("permission_denied")

    async def look(db, limit):
        looks.append(clock.now)
        return await real(db, limit)
    monkeypatch.setattr(writer.call_object_jobs, "holds_more_than", look)

    async def one(n: int) -> dict:
        before = Counter(writer.outcomes)
        assert record(n, answer=random.Random(n).randbytes(60_000)) is not None
        await writer.drain()
        clock.now += 1
        return dict(writer.outcomes - before)
    assert [await one(n) for n in range(2)] == [{"queued": 1}] * 2 and len(looks) == 1
    clock.now += writer._LOOK_EVERY_S
    assert [await one(n) for n in range(2, 12)] == [{"no_room": 1}] * 10 and len(looks) == 2
    assert len(await pending()) == 2 and caplog.text.count("holds more than") == 1
    async with session_maker() as db:
        await db.execute(delete(CallObjectPending))
        await db.commit()
        if db.get_bind().dialect.name == "postgresql":
            assert (await db.execute(text("SELECT pg_total_relation_size('callobjectpending')"))).scalar() > 100_000
    after = [await one(n) for n in range(12, 12 + int(writer._LOOK_EVERY_S))]
    assert after[-1] == {"queued": 1} and len(looks) == 3


async def test_the_queues_size_is_asked_for_again_after_some_bytes(team, bucket, monkeypatch):
    monkeypatch.setattr(writer, "_LOOK_EVERY_BYTES", 50_000)
    setting(monkeypatch, call_store_queue_max_bytes=100_000)
    bucket.always = ObjectStoreError("permission_denied")
    for n in range(6):
        record(n, answer=random.Random(n).randbytes(60_000))
    await writer.drain()
    assert writer.counts()["outcomes"] == {"queued": 2, "no_room": 4}


# --- an erasure -------------------------------------------------------------------------------------


async def erase_team_archive() -> None:
    async with session_maker() as db:
        await call_object_cutoffs.erase_before(
            db, 1, before=utcnow_naive() + timedelta(seconds=1), again_at=utcnow_naive())
        await db.commit()


async def test_an_erasure_during_the_upload_deletes_the_object(team, bucket):
    async def erased_meanwhile(step):
        bucket.during = None
        await erase_team_archive()
    bucket.during = erased_meanwhile
    record()
    await writer.drain()
    assert len(bucket.objects) == 1 and await pending() == {f"{REF}:r0": "delete"}
    assert writer.counts()["outcomes"] == {"uploaded": 1, "erased_after": 1}


async def test_an_erased_call_never_enters_the_queue(team, bucket):
    bucket.always = ObjectStoreError("permission_denied")
    await erase_team_archive()
    record(called_at=utcnow_naive() - timedelta(seconds=1))
    await writer.drain()
    assert await pending() == {f"{REF}:r0": "delete"} and writer.counts()["outcomes"] == {"erased": 1}


# --- shutdown and counts ----------------------------------------------------------------------------


async def test_shutdown_leaves_to_the_queue_what_it_has_no_time_to_upload(team, bucket, monkeypatch):
    monkeypatch.setattr(writer, "UPLOADS_AT_ONCE", 1)
    monkeypatch.setattr(writer, "_gates", None)
    monkeypatch.setattr(writer, "_DRAIN_UPLOADS_S", 0.1)

    async def slow(step):
        await asyncio.sleep(0.3)
    bucket.during = slow
    for n in range(5):
        record(n)
    await writer.drain()
    assert len(bucket.objects) == 1 and len(await pending()) == 4 and not writer._pending
    record(9)
    await writer.drain()
    assert len(bucket.objects) == 2             # and a process that goes on uploads again


async def test_shutdown_ends_though_nothing_answers(team, bucket, monkeypatch):
    monkeypatch.setattr(writer, "_DRAIN_UPLOADS_S", 0.05)
    monkeypatch.setattr(writer, "_DRAIN_REST_S", 0.05)

    async def hangs(step):
        await asyncio.sleep(60)
    bucket.during = hangs
    record()
    await asyncio.wait_for(writer.drain(), timeout=5)
    assert writer.counts()["outcomes"] == {"lost": 1} and writer.counts()["waiting"] == 0


async def test_shutdown_does_not_wait_out_an_upload_that_hangs(team, bucket, monkeypatch):
    assert writer._DRAIN_UPLOADS_S + writer._DRAIN_REST_S <= 8      # the budget of the whole drain
    monkeypatch.setattr(writer, "_ATTEMPT_S", 60.0)
    monkeypatch.setattr(writer, "_DRAIN_UPLOADS_S", 0.05)
    monkeypatch.setattr(writer, "_LAST_TRY_S", 0.05)

    async def hangs(step):
        await asyncio.sleep(60)
    bucket.during = hangs
    for n in range(20):
        record(n)
    await writer.drain()
    assert writer.counts()["outcomes"] == {"queued": 20} and len(await pending()) == 20


async def test_shutdown_goes_on_though_an_upload_runs_out_of_time_in_that_moment(team, bucket, monkeypatch):
    monkeypatch.setattr(writer, "_ATTEMPT_S", 0.05)
    monkeypatch.setattr(writer, "_DRAIN_UPLOADS_S", 0.15)

    async def ends_slowly(step):
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            await asyncio.sleep(0.3)        # its limit has expired and it is still under way
            raise
    bucket.during = ends_slowly
    record()
    await writer.drain()
    assert writer.counts()["outcomes"] == {"queued": 1} and not writer._tries


def test_the_queues_limit_is_at_least_one():
    with pytest.raises(ValueError):
        Settings(call_store_queue_max_bytes=0)
    assert Settings(call_store_queue_max_bytes=1).call_store_queue_max_bytes == 1


async def test_the_app_drains_the_writer_when_it_stops(team, bucket, monkeypatch):
    app = bootstrap.create_app("control")
    async with app.router.lifespan_context(app):
        record()
    assert len(bucket.objects) == 1


async def test_a_drain_that_fails_does_not_stop_the_ones_after_it(team, bucket, monkeypatch, caplog):
    drained = []

    async def fails():
        raise RuntimeError(MARKER)

    async def drains():
        drained.append("archive")
    app = bootstrap.create_app("control")
    with monkeypatch.context() as patch:
        patch.setattr(writer, "drain", fails)
        patch.setattr(archive, "drain", drains)
        async with app.router.lifespan_context(app):
            pass
    assert drained == ["archive"]
    assert "drain of treg.application.call_object_writer failed: RuntimeError" in caplog.text and MARKER not in caplog.text


async def test_the_counts_are_logged_while_there_is_something_new(team, bucket, monkeypatch):
    lines = []
    monkeypatch.setattr(writer, "_COUNTS_EVERY_S", 0.05)
    monkeypatch.setattr(writer.counts_log, "info", lambda message, *args: lines.append(message % args))
    record()
    await asyncio.sleep(0.4)
    assert 1 <= len(lines) <= 3                 # it stopped by itself
    said = json.loads(lines[-1].removeprefix("call_objects "))
    assert said["outcomes"]["uploaded"] == 1 and said["uploads"] == 1 and said["upload_ms_max"] >= 0
    assert (said["waiting"], said["waiting_bytes"], said["paused"]) == (0, 0, False)


async def test_the_admin_report_has_the_counts_and_the_queue(clients, team, bucket, monkeypatch):
    from treg.routers import admin
    setting(monkeypatch, admin_token="ADM-TOKEN")
    headers = {"X-Treg-Token": "ADM-TOKEN"}
    admin._archive_report_cache.clear()
    bucket.always = ObjectStoreError("permission_denied")
    record()
    await writer.drain()
    report = (await clients.get("/admin/archive", headers=headers)).json()["call_objects"]
    assert report["pending"].pop("bytes") > 0 and report["pending"] == {"put": 1, "delete": 0, "parked": 0}
    assert report["outcomes"] == {"queued": 1}
    bucket.always = None
    record(1)
    await writer.drain()
    again = (await clients.get("/admin/archive", headers=headers)).json()["call_objects"]
    assert again["outcomes"] == {"queued": 1, "uploaded": 1, "erased_after": 0}
