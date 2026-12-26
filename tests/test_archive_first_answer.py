"""A question's first answer, written by one statement (`archive._store_first`).

It must leave the rows `_store_locked` would, and step aside whenever it cannot."""

from __future__ import annotations

import asyncio
import json
import re
from datetime import timedelta

import pytest
from sqlalchemy import Text, event, func, select, text
from sqlalchemy.engine import Engine

from treg import archive, archive_bodies
from treg.infra import db as infra_db
from treg.infra.db import session_maker
from treg.models import ArchiveKey, ArchiveObjectPending, ArchiveSnapshot
from tests.test_archive_r2 import r2  # noqa: F401 - fixture

PLAIN = "tikhub.tiktok.video.comments"
RULED = "hunter.people.email.find"          # verified result rules: found / empty / unknown
UNRULED = "akta.companies.enrich"           # none
FOUND = {"data": {"email": "a@example.com", "score": 90}}
EMPTY = {"data": {"email": None, "score": None}}

postgres = pytest.mark.skipif(infra_db._is_sqlite, reason="the one statement is PostgreSQL's")


def _answer(question: str, body: object = FOUND, *, endpoint_id: str = PLAIN, **over) -> dict:
    raw = body if isinstance(body, bytes) else json.dumps(body).encode()
    return {"method": "get", "endpoint_id": endpoint_id, "provider": endpoint_id.split(".")[0],
            "url": f"https://api.example/x?q={question}", "caller_body": b"",
            "headers": {"Accept": " application/json ", "X-Other": "1"}, "status_code": 200,
            "media_type": "application/json", "body": raw, **over}


def _hash(answer: dict) -> str:
    return archive.cache_key(answer["method"], answer["endpoint_id"], answer["url"],
                             answer["caller_body"], answer["headers"], scope=answer.get("scope", ""))


@pytest.fixture
async def first(clients, monkeypatch):
    """What each `_store_first` returned; the endpoints' statistics rows already exist."""
    monkeypatch.setattr(archive, "_write_plan", lambda *a: archive_bodies.WritePlan("db"))
    for endpoint_id in (PLAIN, RULED, UNRULED):
        await archive._store(**_answer("warm-up", endpoint_id=endpoint_id))
    returned: list[bool] = []
    real = archive._store_first

    async def spy(**kw):
        returned.append(await real(**kw))
        return returned[-1]

    monkeypatch.setattr(archive, "_store_first", spy)
    return returned


async def _rows(answer: dict, *, comparable: bool = False) -> tuple[dict, list[dict]]:
    """The question's row and its versions as stored, JSON columns as text. `comparable` drops
    what two recordings never share: ids, times and the question itself."""
    def row(record, model):
        out = {c.name: getattr(record, c.name) for c in model.__table__.columns}
        return {k: str(v) if k in ("volatile_paths", "req_headers", "reported_headers") else v
                for k, v in out.items()}

    def columns(model):
        return [c.cast(Text).label(c.name) if c.type.__class__.__name__ == "JSON" else c
                for c in model.__table__.columns]

    async with session_maker() as s:
        key = row((await s.execute(select(*columns(ArchiveKey)).where(
            ArchiveKey.key_hash == _hash(answer)))).one(), ArchiveKey)
        versions = [row(r, ArchiveSnapshot) for r in (await s.execute(
            select(*columns(ArchiveSnapshot)).where(ArchiveSnapshot.key_id == key["id"])
            .order_by(ArchiveSnapshot.version))).all()]
    if comparable:
        numbers = {v["id"]: v["version"] for v in versions}
        assert key["created_at"] is not None and key["fetched_at"] == versions[-1]["fetched_at"]
        key["result_snapshot_id"] = numbers.get(key["result_snapshot_id"])
        key["last_requested_at"] = key["last_requested_at"] == key["fetched_at"]
        for name in ("id", "key_hash", "req_url", "fetched_at", "created_at", "last_changed_at"):
            key.pop(name)
        for v in versions:
            v["body_of"] = numbers.get(v["body_of"])
            for name in ("id", "key_id", "fetched_at"):
                v.pop(name)
    return key, versions


CASES = {
    "plain": {},
    "no result rules": {"endpoint_id": UNRULED},
    "found": {"endpoint_id": RULED},
    "empty": {"endpoint_id": RULED, "body": EMPTY},
    "unknown": {"endpoint_id": RULED, "body": b"not json"},
    "post": {"method": "post", "caller_body": b'{"q": 1}', "headers": {}},
    "large question": {"method": "post", "caller_body": b"q" * 200_000},
    "compressed": {"body": {"rows": ["x"] * 500}},
    "not utf-8": {"body": b"\xff\x00\xfe"},
    "own credential": {"origin_org_id": 7},
    "reported charge": {"reported_headers": {"x-cost": "3"}},
    "nothing reported": {"reported_headers": {}},
    "not kept": {"plan": archive_bodies.WritePlan(None, reason="policy_or_size")},
}


@postgres
@pytest.mark.parametrize("case", CASES)
async def test_the_rows_are_those_the_other_path_writes(first, monkeypatch, case):
    one, other = _answer("one", **CASES[case]), _answer("other", **CASES[case])
    await archive._store(**one)
    assert first == [True]

    async def declines(**kw):
        return False

    with monkeypatch.context() as patch:
        patch.setattr(archive, "_store_first", declines)
        await archive._store(**other)
    assert await _rows(one, comparable=True) == await _rows(other, comparable=True)

    # A later answer continues from the row as it would from the other path's.
    for answer in (one, other):
        await archive._store(**answer)
        await archive._store(**{**answer, "body": b'{"changed": true}'})
    assert first == [True, False, False, False, False]
    assert await _rows(one, comparable=True) == await _rows(other, comparable=True)


def test_the_cases_cover_endpoints_with_and_without_result_rules():
    from treg.domain.catalog.results import has_result_rules
    assert (has_result_rules(RULED), has_result_rules(UNRULED)) == (True, False)


def test_the_statement_covers_every_column():
    sql, arguments = archive._first_answer_sql()
    for model in (ArchiveKey, ArchiveSnapshot):
        head = sql.split(f"INSERT INTO {model.__tablename__} (")[1].split(")")[0]
        assert head.split(", ") == [c.name for c in model.__table__.columns]
    required = {"key_hash": "k", "endpoint_id": "e", "content_hash": "c"}
    bound = arguments(required, required, False, False)
    assert {int(n) for n in re.findall(r"\$(\d+)::", sql)} == set(range(1, len(bound) + 1))


@postgres
async def test_concurrent_first_answers_all_land(first):
    """Several processes: their in-process key locks do not see each other."""
    answers = [_answer("race", {"n": n}) for n in range(6)]
    key_hash = _hash(answers[0])

    async def process(answer):
        kw = {**answer, "key_hash": key_hash, "body_hash": archive.content_hash(answer["body"]),
              "plan": archive_bodies.WritePlan("db"), "origin_org_id": None, "reported_headers": None,
              "answer": archive._Answer(PLAIN, 200, answer["body"])}
        if not await archive._store_first(**kw):
            await archive._store_locked(**kw, ignored_matches=set())

    await asyncio.gather(*(process(answer) for answer in answers))
    assert first.count(True) == 1
    _, versions = await _rows(answers[0])
    assert [v["version"] for v in versions] == [1, 2, 3, 4, 5, 6]


@postgres
@pytest.mark.parametrize("deleting", [False, True])
async def test_a_body_retention_may_be_deleting_goes_the_other_way(first, r2, monkeypatch, deleting):
    monkeypatch.setattr(archive, "_write_plan", lambda *a: archive_bodies.WritePlan("r2"))

    async def unseen(_hash):                          # the mark came after the look before the upload
        return None

    monkeypatch.setattr(archive, "_object_being_deleted", unseen)
    answer = _answer("marked")
    async with session_maker() as s:
        s.add(ArchiveObjectPending(content_hash=archive.content_hash(answer["body"]), deleting=deleting,
                                   recorded_at=archive._utcnow() - timedelta(days=9)))
        await s.commit()
    await archive._store(**answer)
    assert first == [False]
    _, (version,) = await _rows(answer)
    # An object that may be gone is not relied on: the row carries the bytes itself.
    assert (version["body_storage"], version["body"] is not None) == (("db", True) if deleting else ("r2", False))


@postgres
async def test_an_uploaded_body_is_named_by_the_one_statement(first, r2, monkeypatch):
    monkeypatch.setattr(archive, "_write_plan", lambda *a: archive_bodies.WritePlan("r2"))
    await archive._store(**_answer("uploaded"))
    assert first == [True]
    _, (version,) = await _rows(_answer("uploaded"))
    assert (version["body_storage"], version["body"]) == ("r2", None)


async def test_what_never_takes_the_one_statement(first):
    await archive._store(**_answer("private", scope="org:7", origin_org_id=7))
    await archive._store(**_answer("terminal", origin="async_terminal"))
    archive._stat_rows.clear()                       # this process has not seen the statistics row
    await archive._store(**_answer("unseen"))
    assert first == []
    for question, over in (("private", {"scope": "org:7"}), ("terminal", {}), ("unseen", {})):
        assert len((await _rows(_answer(question, **over)))[1]) == 1


@pytest.mark.skipif(not infra_db._is_sqlite, reason="SQLite's own path")
async def test_sqlite_records_the_other_way(first):
    await archive._store(**_answer("sqlite"))
    assert first == [False]
    assert len((await _rows(_answer("sqlite")))[1]) == 1


@postgres
async def test_it_counts_as_one_new_question(first):
    archive._stat_deltas.clear()
    answer = _answer("counted")
    await archive._store(**answer)
    delta = archive._stat_deltas[PLAIN]
    assert {k: delta[k] for k in archive._STAT_COUNTS} == {
        "keys": 1, "stable": 0, "changed": 0, "snapshots": 1, "bodies_kept": 1,
        "kept_bytes": len(answer["body"])}


@postgres
async def test_one_statement_and_the_setting_does_not_outlive_it(first):
    statements: list[tuple] = []

    def seen(connection, _cursor, statement, *_):
        statements.append((connection.engine, statement))

    event.listen(Engine, "before_cursor_execute", seen)
    try:
        await archive._store(**_answer("counted statements"))
    finally:
        event.remove(Engine, "before_cursor_execute", seen)
    engine = infra_db._background_engine
    assert first == [True]
    (used, statement), = statements
    assert used.pool is engine.sync_engine.pool
    assert "set_config('synchronous_commit', 'off', true)" in statement
    held = [await engine.connect() for _ in range(max(1, engine.pool.checkedin()))]
    try:                                             # every connection the pool kept, so its own too
        for connection in held:
            assert (await connection.execute(text("SHOW synchronous_commit"))).scalar_one() == "on"
            # and none was left in autocommit: the second statement is in the first one's transaction
            assert await connection.scalar(text("SELECT now() = statement_timestamp()")) is False
    finally:
        for connection in held:
            await connection.close()


@postgres
async def test_a_cancelled_statement_leaves_the_pool_usable(first, monkeypatch, caplog):
    """Another writer holds the question uncommitted, so the statement waits on it when the
    deadline cancels: nothing is written, and the slot's connection serves the next recording."""
    monkeypatch.setattr(archive, "_STORE_TIMEOUT_S", 0.6)
    answer = _answer("held")
    async with session_maker() as s:
        s.add(ArchiveKey(key_hash=_hash(answer), endpoint_id=PLAIN))
        await s.flush()
        await archive._store(**answer)
        assert "record_timeout" in caplog.text and first == []
        await s.rollback()
    monkeypatch.setattr(archive, "_STORE_TIMEOUT_S", 30)
    await archive.drain()                            # the touch a dropped recording leaves behind
    archive._stat_rows.add(PLAIN)                    # drain forgets them
    async with session_maker() as s:
        assert await s.scalar(select(func.count()).select_from(ArchiveKey).where(
            ArchiveKey.key_hash == _hash(answer))) == 0
    assert infra_db._background_engine.pool.checkedout() == 0
    await archive._store(**answer)
    assert first == [True]
    assert len((await _rows(answer))[1]) == 1


@postgres
async def test_falling_back_does_not_repeat_the_work_on_the_body(first, monkeypatch):
    from treg.domain.catalog import results

    answer = _answer("repeated", {"rows": ["x"] * 500}, endpoint_id=RULED)
    await archive._store(**answer)
    done: list[str] = []
    real_pack, real_classify = archive._pack, results.classify
    monkeypatch.setattr(archive, "_pack", lambda body: done.append("pack") or real_pack(body))
    monkeypatch.setattr(results, "classify", lambda *a: done.append("classify") or real_classify(*a))
    report = archive_bodies.StorageReport()
    await archive._store(**answer, observation=report)
    assert first == [True, False]
    assert sorted(done) == ["classify", "pack"]


def test_a_phase_entered_twice_reports_both_times(monkeypatch):
    clock = iter((1.0, 1.5, 10.0, 10.25))
    monkeypatch.setattr(archive_bodies.time, "monotonic", lambda: next(clock))
    report = archive_bodies.StorageReport()
    for _ in range(2):
        with report.measure("record_db"):
            pass
    assert report.timings["record_db"] == 750
