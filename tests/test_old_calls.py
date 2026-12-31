"""Old calls read from ClickHouse (docs/context/architecture/old-calls.md).

The tests against a real ClickHouse need TREG_TEST_CLICKHOUSE_URL, an address with a login that may
create databases and users (CONTRIBUTING.md); without it they skip. The failures run against a
server of this file."""
from __future__ import annotations

import asyncio
import contextlib
import itertools
import json
import os
import time
from datetime import datetime, timedelta
from types import SimpleNamespace
from urllib.parse import urlsplit

import httpx
import pytest
from pydantic import ValidationError
from sqlalchemy import delete, event, func, select, text, update

from conftest import seed_teams
from treg import archive, worker
from treg.application import call_history, feedback, old_calls, old_calls_check
from treg.application.old_calls import OldCallsUnavailable, Scope
from treg.application.onboard import demo
from treg.config import Settings, get_settings
from treg.domain.identity.access import Caller
from treg.infra import clickhouse
from treg.infra import db as infra_db
from treg.infra.db import reset_db, session_maker
from treg.models import (CallMark, CallRecord, CallRecordRemoval, CallReview, EndUser, Ephemeral, Feedback,
                         LedgerEntry, Org, RunRecord, User)
from test_mcp_directory import _rpc, paired_mcp_session
from test_tag_billing import _mint_agent

ADMIN = os.environ.get("TREG_TEST_CLICKHOUSE_URL", "")
needs_clickhouse = pytest.mark.skipif(not ADMIN, reason="needs TREG_TEST_CLICKHOUSE_URL")

DAYS = 14
TODAY = datetime(2026, 10, 20)
LINE = TODAY - timedelta(days=DAYS)
SINCE = LINE - timedelta(days=100)   # when the teams here were made

# The columns treg reads, plus the one it filters an end user by and the copy's own time.
TABLE = """CREATE TABLE callrecord (
    id Int64, org_id Int32, user_email String, tool_name String, method String, path String,
    status_code Int32, created_at DateTime64(6, 'UTC'), kind String, client String,
    endpoint_id Nullable(String), provider Nullable(String), credential_tier Nullable(String),
    cost_estimated_micro Nullable(Int32), cost_observed_micro Nullable(Int32),
    cost_charged_micro Nullable(Int32), duration_ms Nullable(Int32), response_bytes Nullable(Int32),
    params_hash Nullable(String), refused_by Nullable(String), call_ref String, budget_dim String,
    budget_val String, tags Nullable(String), cached Bool, archive_key_hash Nullable(String),
    archive_content_hash Nullable(String), api_key_id Nullable(Int32), api_key_name Nullable(String),
    api_key_prefix Nullable(String), served_call_ref Nullable(String),
    served_content_hash Nullable(String), end_user_id Nullable(Int32), route_cost_hit Nullable(Bool),
    _loaded_at DateTime64(3, 'UTC'), INDEX by_ref call_ref TYPE bloom_filter GRANULARITY 1
) ENGINE = ReplacingMergeTree(_loaded_at) PARTITION BY toYYYYMM(created_at)
ORDER BY (org_id, created_at, id)"""
COPIED = list(old_calls.COLUMNS)
_databases = itertools.count()   # each test file that imports the fixture sets up its own


def _admin(sql: str, database: str = "default", body: str = "") -> None:
    url = urlsplit(ADMIN)
    r = httpx.post(f"{url.scheme}://{url.hostname}:{url.port}/", params={"query": sql, "database": database},
                   content=body, auth=(url.username, url.password or ""))
    assert r.status_code == 200, r.text


@pytest.fixture(scope="session")
def clickhouse_login():
    """A database of this process and the read-only login the fragment describes."""
    name, url = f"oldcalls_{os.getpid()}_{next(_databases)}", urlsplit(ADMIN)
    _admin(f"CREATE DATABASE {name}")
    _admin(TABLE, name)
    _admin(f"CREATE USER {name} IDENTIFIED BY 'reader' DEFAULT DATABASE {name} SETTINGS readonly = 2")
    _admin(f"GRANT SELECT({', '.join(COPIED)}) ON {name}.callrecord TO {name}")
    yield name, f"{url.scheme}://{url.hostname}:{url.port}"
    _admin(f"DROP USER {name}")
    _admin(f"DROP DATABASE {name}")


def _configure(monkeypatch, url: str, user: str = "reader") -> None:
    s = get_settings()
    for name, value in {"old_calls_url": url, "old_calls_user": user, "old_calls_password": "reader",
                        "old_calls_after_days": DAYS}.items():
        monkeypatch.setattr(s, name, value)
    monkeypatch.setattr(old_calls, "day_start_utc", lambda: TODAY)


@pytest.fixture
async def ch(clickhouse_login, monkeypatch):
    """treg reads old calls from an empty table. `copy` fills it from this database."""
    name, url = clickhouse_login
    _admin("TRUNCATE TABLE callrecord", name)
    _configure(monkeypatch, url, name)
    return name


def _insert(database: str, rows: list[dict], loaded_at: datetime) -> None:
    lines = [json.dumps({**row, "created_at": str(row["created_at"]), "_loaded_at": str(loaded_at),
                         "tags": None if row["tags"] is None else json.dumps(row["tags"])}) for row in rows]
    _admin(f"INSERT INTO callrecord ({', '.join([*COPIED, '_loaded_at'])}) FORMAT JSONEachRow", database,
           "\n".join(lines))


async def copy(database: str) -> None:
    """Every call of this database, in two copies: an earlier one with other values, stored last."""
    async with session_maker() as db:
        rows = [{c: getattr(r, c) for c in COPIED} for r in (await db.execute(select(CallRecord))).scalars()]
    rows = [{**r, "org_id": r["org_id"] or 0} for r in rows]
    _admin("SYSTEM STOP MERGES callrecord", database)
    _insert(database, rows, TODAY)
    _insert(database, [{**r, "status_code": 599, "cost_charged_micro": 1, "path": "stale"} for r in rows],
            TODAY - timedelta(hours=1))


async def drop_old_calls() -> None:
    async with session_maker() as db:
        await db.execute(delete(CallRecord).where(CallRecord.created_at < LINE))
        await db.commit()


def call(org: int, at: float, **extra) -> CallRecord:
    """A call `at` seconds after the line."""
    return CallRecord(**{"org_id": org, "user_email": "a@example.com", "tool_name": "serp", "method": "GET",
                         "path": "https://api.example.com/search?q=1", "status_code": 200, "kind": "call",
                         "created_at": LINE + timedelta(seconds=at), **extra})


async def store(*rows) -> None:
    async with session_maker() as db:
        for row in rows:   # one by one: ids follow this order
            db.add(row)
            await db.flush()
        await db.commit()


@contextlib.asynccontextmanager
async def server(monkeypatch, answer):
    """A ClickHouse that gives every query the bytes of `answer`, a list of them a piece at a time,
    or waits while it is None. A function gives the answer to the query of that number, from 1."""
    asked: list[bytes] = []

    async def serve(reader, writer):
        with contextlib.suppress(ConnectionError, asyncio.IncompleteReadError):
            head = await reader.readuntil(b"\r\n\r\n")
            length = next(int(part.split(b":")[1]) for part in head.lower().split(b"\r\n")
                          if part.startswith(b"content-length"))
            asked.append(head + await reader.readexactly(length))
            given = answer(len(asked)) if callable(answer) else answer
            if given is None:
                await asyncio.sleep(30)
            for piece in given if isinstance(given, list) else [given]:
                writer.write(piece)
                await writer.drain()
                if isinstance(given, list):
                    await asyncio.sleep(0.05)
        writer.close()

    listening = await asyncio.start_server(serve, "127.0.0.1", 0)
    _configure(monkeypatch, f"http://127.0.0.1:{listening.sockets[0].getsockname()[1]}")
    try:
        yield asked
    finally:
        listening.close()


def _http(body: str, status: str = "200 OK", headers: str = "", length: int | None = None) -> bytes:
    return (f"HTTP/1.1 {status}\r\nContent-Length: {len(body) if length is None else length}\r\n"
            f"{headers}\r\n{body}").encode()


# What ClickHouse can do instead of answering. The two `cut` ones send rows first.
FAILURES = {
    "error": _http("Code: 241. DB::Exception: secret-value", "500 Internal Server Error",
                   "X-ClickHouse-Exception-Code: 241\r\n"),
    "slow": None,
    # Each byte comes within the client's own read timeout, which has no say over the whole body.
    "never idle, never done": [_http("", length=40), *([b" "] * 17), b'{"data": [], "rows": 0}'],
    "an error status with an answer": _http('{"data": [], "rows": 0}', "502 Bad Gateway"),
    "cut, connection lost": _http('{"meta": [], "data": [[1], [2]', length=5000),
    "cut, error in the body": _http('{"meta": [], "data": [[1],\nCode: 395. DB::Exception: secret-value'),
    "error as a field": _http('{"meta": [], "data": [], "rows": 0, "exception": "Code: 395"}'),
    "fewer rows than counted": _http('{"meta": [], "data": [], "rows": 3}'),
    "not ClickHouse": _http("<html>"),
}


@pytest.fixture(params=FAILURES)
async def failing(request, monkeypatch):
    monkeypatch.setattr(clickhouse, "TIMEOUT_S", 0.3)
    async with server(monkeypatch, FAILURES[request.param]) as asked:
        yield asked


@pytest.fixture
async def database():
    await reset_db()
    await seed_teams(1, 2)


def scope(org: int = 1, pins: dict | None = None, end_user: str | None = None) -> Scope:
    return Scope(org, SINCE, pins, end_user)


# --- the reads --------------------------------------------------------------------------------


async def every_read(scope: Scope, target: CallRecord) -> list[list[CallRecord]]:
    """What each read of the module gives this reader, asked for `target` where it names a call."""
    return [await old_calls.newest_by_time(scope, LINE, limit=50),
            await old_calls.newest_by_id(scope, LINE, limit=50),
            [c for c in [await old_calls.by_id(scope, LINE, target.id)] if c],
            [c for c in [await old_calls.by_ref(scope, LINE, target.call_ref)] if c],
            await old_calls.children(scope, LINE, call(scope.org_id, -1, call_ref=target.call_ref.split(":")[0]),
                                     LINE - timedelta(hours=2)),
            await old_calls.by_refs(scope, LINE, [target.call_ref]),
            await old_calls.oldest_by_time(scope, LINE, limit=50, since=SINCE)]


@needs_clickhouse
async def test_no_read_gives_another_teams_calls(database, ch):
    mine, theirs = call(1, -60, call_ref="mine:r0"), call(2, -60, call_ref="theirs:r0")
    nobodys = call(None, -60, call_ref="nobodys:r0")
    await store(mine, theirs, nobodys)
    await copy(ch)
    assert [[c.id for c in found] for found in await every_read(scope(1), mine)] == [[mine.id]] * 7
    for target in (theirs, nobodys):
        lists, single = (await every_read(scope(1), target))[:2], (await every_read(scope(1), target))[2:]
        assert [[c.id for c in found] for found in lists] == [[mine.id]] * 2
        assert [[c.id for c in found] for found in single] == [[]] * 4 + [[mine.id]]
        assert await old_calls.on_file(scope(1), LINE, [target.call_ref, mine.call_ref]) == {mine.call_ref}


@pytest.mark.parametrize("org", [0, -1, None])
def test_a_read_without_a_team_is_refused(org):
    with pytest.raises(ValueError):
        Scope(org, SINCE, None, None)


@needs_clickhouse
@pytest.mark.parametrize("value", ["a", "a\\b\t'c'\n{x}", "", "日本", "null"])
async def test_pins_keep_only_calls_that_carry_every_one(database, ch, value):
    pinned = call(1, -60, tags={"customer": value, "region": "eu"}, call_ref="pinned:r0")
    others = [call(1, -60, tags=tags, call_ref=f"other{i}:r0") for i, tags in enumerate(
        [None, {}, {"region": "eu"}, {"customer": value + "x", "region": "eu"}, {"customer": value}])]
    await store(pinned, *others)
    await copy(ch)
    pins = scope(pins={"customer": value, "region": "eu"})
    for target in (pinned, *others):
        lists = await every_read(pins, target)
        assert [[c.call_ref for c in found] for found in lists] == [["pinned:r0"]] * 2 + (
            [["pinned:r0"]] * 5 if target is pinned else [[]] * 4 + [["pinned:r0"]])
    assert await old_calls.on_file(pins, LINE, [c.call_ref for c in others]) == set()


@needs_clickhouse
async def test_an_end_user_sees_only_its_own_calls(database, ch):
    ann, elsewhere = EndUser(org_id=1, external_id="ann"), EndUser(org_id=2, external_id="bob")
    await store(ann, elsewhere)
    hers, other = call(1, -60, end_user_id=ann.id, call_ref="hers:r0"), call(1, -60, call_ref="other:r0")
    await store(hers, other)
    await copy(ch)
    assert [[c.id for c in found] for found in await every_read(scope(end_user=" ann "), hers)] == [[hers.id]] * 7
    assert [[c.id for c in found] for found in (await every_read(scope(end_user="ann"), other))[2:]] == [[]] * 4 + [[hers.id]]
    # Another team's end user, and one nobody has: no call, never every call.
    for name in ("bob", "nobody"):
        assert await every_read(scope(end_user=name), hers) == [[]] * 7


@needs_clickhouse
async def test_an_old_call_reads_as_the_row_it_was(database, ch):
    """The newest copy, with the types of the database row."""
    full = call(1, -60.123456, endpoint_id="serp.search", provider="serp", credential_tier="platform",
                cost_estimated_micro=5, cost_observed_micro=0, cost_charged_micro=7, duration_ms=9,
                response_bytes=10, params_hash="p", refused_by="cap", call_ref="ref", budget_dim="customer",
                budget_val="a", tags={"customer": "é\"\\\n"}, cached=True, archive_key_hash="k",
                archive_content_hash="c", api_key_id=7, api_key_name="n", api_key_prefix="x",
                served_call_ref="ref:r1", served_content_hash="s", route_cost_hit=False)
    await store(full, call(1, -30))
    await copy(ch)
    async with session_maker() as db:
        rows = (await db.execute(select(CallRecord).order_by(CallRecord.id.desc()))).scalars().all()
    old = await old_calls.newest_by_id(scope(), LINE, limit=10)
    assert [[getattr(r, c) for c in old_calls.COLUMNS] for r in old] == [
        [getattr(r, c) for c in old_calls.COLUMNS] for r in rows]
    assert [type(getattr(old[1], c)) for c in old_calls.COLUMNS] == [
        type(getattr(rows[1], c)) for c in old_calls.COLUMNS]


@needs_clickhouse
async def test_only_calls_before_the_line_are_read(database, ch):
    before, at = call(1, -0.000001, call_ref="before"), call(1, 0, call_ref="at")
    await store(before, at)
    await copy(ch)
    found = [[c.id for c in calls] for calls in await every_read(scope(), at)]
    assert [*found[:4], *found[5:]] == [[before.id], [before.id], [], [], [], [before.id]]


@needs_clickhouse
async def test_an_erasure_applies_before_clickhouse_has_it(database, ch):
    held = {"archive_key_hash": "k", "archive_content_hash": "c", "served_content_hash": "s", "params_hash": "p"}
    await store(*(call(1, -60, call_ref=ref, **held) for ref in ("kept", "unlinked", "trimmed")))
    await copy(ch)
    await store(*(CallRecordRemoval(org_id=org, call_ref=ref, trimmed=trim) for org, ref, trim in [
        (1, "unlinked", False), (1, "trimmed", True), (1, "trimmed", False), (2, "kept", True), (1, None, False)]))
    seen = {c.call_ref: (c.archive_key_hash, c.archive_content_hash, c.served_content_hash, c.params_hash, c.path)
            for c in await old_calls.newest_by_id(scope(), LINE, limit=10)}
    path = "https://api.example.com/search?q=1"
    assert seen == {"kept": ("k", "c", "s", "p", path), "unlinked": (None, None, None, "p", path),
                    "trimmed": (None, None, None, None, "https://api.example.com")}


@needs_clickhouse
@pytest.mark.parametrize("entry_at, kind, queries", [
    (-60, "settle", 1),                            # near the call
    (3 * 86400, "settle", 1),                      # the charge was applied late: found everywhere
    (8 * 86400, "settle", 1),
    (-20 * 86400, "settle", 2),
    (None, None, 1),
    (0, "reserve", 0),                             # taken before the call was made, which is not old
])
async def test_a_reference_is_found_whatever_its_ledger_entry_says(database, ch, monkeypatch, entry_at, kind,
                                                                   queries):
    await store(call(1, -120, call_ref="ref"))
    if entry_at is not None:
        await store(LedgerEntry(id="e", org_id=1, kind=kind, amount_micro=-1, call_id="ref",
                                created_at=LINE + timedelta(seconds=entry_at)))
    await copy(ch)
    asked, real = [], clickhouse.query

    async def count(*args, **kwargs):
        asked.append(args)
        return await real(*args, **kwargs)

    monkeypatch.setattr(clickhouse, "query", count)
    found = await old_calls.by_ref(scope(), LINE, "ref")
    assert (found is not None, len(asked)) == (queries > 0, queries)


@needs_clickhouse
async def test_every_row_of_several_references_is_read(database, ch, monkeypatch):
    """Over more than one query, both rows of a reference that has two, and none of another team's."""
    monkeypatch.setattr(old_calls, "_REFS", 2)
    mine = [call(1, -60 - i, call_ref=ref) for i, ref in enumerate(["a", "a", "b", "c"])]
    await store(*mine, call(1, -60, call_ref="d"), call(2, -60, call_ref="b"), call(1, 60, call_ref="c"))
    await copy(ch)
    found = await old_calls.by_refs(scope(), LINE, ["c", "a", "", "b", "unknown"])
    assert [c.id for c in found] == [c.id for c in mine]


@needs_clickhouse
@pytest.mark.parametrize("days, at_once, queries", [
    (14, 200, [("far edge late b a none", 4)]),
    (5, 200, [("far edge", 2), ("late b a none", 2)]),                 # too many days for one query
    (2, 200, [("far", 1), ("edge", 1), ("late", 1), ("b", 1), ("a none", 1)]),
    (14, 3, [("far edge late", 3), ("b a none", 1)]),
])
async def test_only_references_missed_near_their_ledger_entry_are_looked_for_everywhere(
        database, ch, monkeypatch, days, at_once, queries):
    """`edge` has a row just inside its window and one just outside; `late` was charged days after its
    call, `bare` never. What is near in time shares a window, and no window reaches the rest."""
    monkeypatch.setattr(old_calls, "_NEAR_AT_ONCE", timedelta(days=days, minutes=1))
    monkeypatch.setattr(old_calls, "_REFS", at_once)
    day = 86400
    calls = {"a": -60, "b": -day, "far": -50 * day, "late": -30 * day, "bare": -40 * day}
    rows = [call(1, at, call_ref=ref) for ref, at in calls.items()]
    rows += [call(1, at, call_ref="edge") for at in (-21 * day + 5, -21 * day - 5)]
    entries = {"a": -30, "b": -day + 30, "far": -50 * day + 30, "late": -5 * day, "edge": -20 * day, "none": -60}
    await store(*rows, *(LedgerEntry(id=ref, org_id=1, kind="settle", amount_micro=-1, call_id=ref,
                                     created_at=LINE + timedelta(seconds=at)) for ref, at in entries.items()))
    await copy(ch)
    asked, real = [], clickhouse.query

    async def watch(sql, params, **limits):
        asked.append(({v for k, v in params.items() if k.startswith("ref")},
                      sum(k.startswith("until") for k in params), params["since"]))
        return await real(sql, params, **limits)

    monkeypatch.setattr(clickhouse, "query", watch)
    found = await old_calls.by_refs(scope(), LINE, [*entries, "bare"])
    assert [c.id for c in found] == sorted(c.id for c in rows)
    near = [(refs, windows) for refs, windows, _ in asked if windows]
    assert near == [(set(refs.split()), windows) for refs, windows in queries]
    assert asked[0][2] == LINE - timedelta(seconds=51 * day - 30)
    everywhere = asked[len(near):]
    assert set().union(*(refs for refs, _, _ in everywhere)) == {"late", "edge", "none", "bare"}
    assert {since for _, _, since in everywhere} == {SINCE}


@needs_clickhouse
@pytest.mark.parametrize("limit", [1, 2, 3, 100])
async def test_a_search_walks_every_old_call_once(database, ch, limit):
    """Of every kind, also several of one moment over the end of a page, and erased where one was."""
    rows = [call(1, at, call_ref=f"c{i}", kind=kind, archive_key_hash="k") for i, (at, kind) in enumerate(
        [(-9, "call"), (-50, "async_poll"), (-9, "local_run"), (-9, "call"), (-9.000001, "call"), (-900, "call")])]
    await store(*rows, call(1, -90 * 86400), CallRecordRemoval(org_id=1, call_ref="c3", trimmed=True))
    await copy(ch)
    walked, after = [], None
    while page := await old_calls.oldest_by_time(scope(), LINE, limit=limit, since=LINE - timedelta(days=1), after=after):
        assert len(page) <= limit
        walked += page
        after = (page[-1].created_at, page[-1].id)
    assert [c.id for c in walked] == [rows[i].id for i in (5, 1, 4, 0, 2, 3)]
    assert [(c.path, c.archive_key_hash) for c in walked[-2:]] == [
        ("https://api.example.com/search?q=1", "k"), ("https://api.example.com", None)]


@needs_clickhouse
async def test_children_written_after_their_parent_are_read_within_the_margin(database, ch):
    parent = call(1, -300, call_ref="a")
    await store(parent, *(call(1, at, call_ref=f"a:r{i}") for i, at in enumerate([-310, -200, -100])))
    await copy(ch)
    for margin, refs in ((0, ["a:r0"]), (120, ["a:r0", "a:r1"])):
        found = await old_calls.children(scope(), LINE, parent, SINCE, timedelta(seconds=margin))
        assert [c.call_ref for c in found] == refs


@needs_clickhouse
async def test_a_set_that_is_too_large_is_a_failure_and_not_a_part(database, ch, monkeypatch):
    monkeypatch.setattr(old_calls, "_MAX_WHOLE", 1)
    await store(call(1, -60, call_ref="a"), call(1, -60, call_ref="b"))
    await copy(ch)
    assert len(await old_calls.by_refs(scope(), LINE, ["a"])) == 1
    with pytest.raises(OldCallsUnavailable):
        await old_calls.by_refs(scope(), LINE, ["a", "b"])


@needs_clickhouse
async def test_no_read_goes_back_before_the_team(database, ch):
    """What a deleted team of the same id left there, one row with a reference and one without."""
    left, mine = call(1, -120, call_ref="left:r0"), call(1, -60, call_ref="mine:r0")
    await store(left, call(1, -120), mine)
    await copy(ch)
    since = Scope(1, LINE - timedelta(seconds=90), None, None)
    assert [[c.id for c in found] for found in await every_read(since, left)] == [[mine.id]] * 2 + [[]] * 4 + [[mine.id]]
    assert [[c.id for c in found] for found in await every_read(since, mine)] == [[mine.id]] * 7
    assert await old_calls.on_file(since, LINE, ["left:r0", "mine:r0"]) == {"mine:r0"}


async def test_a_team_made_at_the_line_never_asks(database, monkeypatch):
    async with server(monkeypatch, FAILURES["error"]) as asked:
        at = Scope(1, LINE, None, None)
        assert await every_read(at, call(1, -60, id=1, call_ref="ref:r0")) == [[]] * 7
        assert await old_calls.on_file(at, LINE, ["ref"]) == set()
        assert asked == []


async def test_a_demo_team_begins_with_itself_too(database):
    """Its sample calls are older, and a bound that let them in would let in a deleted team's."""
    async with session_maker() as db:
        owner = User(email="owner@example.com")
        db.add(owner)
        await db.flush()
        await demo.provision(db, owner, "Demo")
        await db.commit()
        org = (await db.execute(select(Org).where(Org.demo))).scalar_one()
        first = (await db.execute(select(func.min(CallRecord.created_at)).where(
            CallRecord.org_id == org.id))).scalar_one()
    caller = Caller(membership=demo.Membership(org_id=org.id), user=owner, org=org, api_key=None)
    assert first < org.created_at == Scope.of(caller, None).team_since


async def test_a_reference_that_cannot_be_old_is_not_looked_for(database, monkeypatch):
    await store(*(LedgerEntry(id=f"{ref}-{kind}", org_id=1, kind=kind, amount_micro=-1, call_id=ref,
                              created_at=LINE + timedelta(seconds=at))
                  for ref, kind, at in [("recent", "reserve", 0), ("recent", "settle", 9), ("before", "reserve", -1),
                                        ("late", "settle", 9)]))
    async with server(monkeypatch, _http('{"data": [], "rows": 0}')) as asked:
        for ref in ("recent", "sf1_ref", ""):
            assert await old_calls.by_ref(scope(), LINE, ref) is None
        assert await old_calls.on_file(scope(), LINE, ["recent", "sf1_ref", ""]) == set()
        assert asked == []
        # Of several, only those that can be old are asked for.
        await old_calls.on_file(scope(), LINE, ["recent", "sf1_ref", "before", "late", "unknown"])
    assert [ref for ref in (b"recent", b"sf1_ref", b"before", b"late", b"unknown") if ref in asked[0]] == [
        b"before", b"late", b"unknown"]


@pytest.fixture
def contrary_login(ch, clickhouse_login):
    """A login whose own settings would cut an answer short, use an old copy, or write it otherwise."""
    name, _ = clickhouse_login
    _admin(f"ALTER USER {name} SETTINGS readonly = 2, read_overflow_mode = 'break', timeout_overflow_mode = 'break', "
           "result_overflow_mode = 'break', use_skip_indexes_if_final_exact_mode = 0, "
           "output_format_json_quote_64bit_integers = 1, date_time_output_format = 'iso'")
    yield name
    _admin(f"ALTER USER {name} SETTINGS readonly = 2")


@needs_clickhouse
async def test_the_logins_own_settings_do_not_change_an_answer(database, contrary_login):
    await store(call(1, -60, call_ref="now"))
    async with session_maker() as db:
        row = (await db.execute(select(CallRecord))).scalar_one()
        values = {c: getattr(row, c) for c in COPIED}
    _admin("SYSTEM STOP MERGES callrecord", contrary_login)
    _insert(contrary_login, [{**values, "call_ref": "before"}], TODAY - timedelta(hours=1))
    _insert(contrary_login, [values], TODAY)
    # Asked for alone: the index would leave the newer copy, which does not have it, out of the read.
    assert await old_calls.on_file(scope(), LINE, ["before"]) == set()
    assert await old_calls.on_file(scope(), LINE, ["now"]) == {"now"}
    [found] = await old_calls.newest_by_id(scope(), LINE, limit=5)
    assert (found.id, found.created_at) == (row.id, row.created_at)


@needs_clickhouse
async def test_a_read_limit_is_a_failure_and_not_a_shorter_answer(database, contrary_login):
    _admin("INSERT INTO callrecord (id, org_id, created_at, call_ref) SELECT number, 1, "
           "toDateTime64('2026-10-01 00:00:00', 6, 'UTC') + number, '' FROM numbers(40000)", contrary_login)
    assert [c.id for c in await old_calls.newest_by_id(scope(), LINE, limit=2)] == [39999, 39998]
    _admin(f"ALTER USER {contrary_login} SETTINGS readonly = 2, max_rows_to_read = 100, read_overflow_mode = 'break'")
    with pytest.raises(OldCallsUnavailable):
        await old_calls.newest_by_id(scope(), LINE, limit=2)


@needs_clickhouse
async def test_a_server_that_does_not_know_a_setting_fails_loudly(database, ch, monkeypatch, caplog):
    monkeypatch.setitem(clickhouse._SETTINGS, "no_such_setting", 1)
    with pytest.raises(OldCallsUnavailable):
        await old_calls.newest_by_id(scope(), LINE, limit=2)
    assert "exception code 115" in caplog.text


# --- failures ---------------------------------------------------------------------------------


async def test_a_failure_is_no_answer_and_tells_nobody_the_query(database, failing, caplog):
    for read in (old_calls.newest_by_time(scope(), LINE, limit=5), old_calls.newest_by_id(scope(), LINE, limit=5),
                 old_calls.by_id(scope(), LINE, 1), old_calls.by_ref(scope(), LINE, "private-ref"),
                 old_calls.on_file(scope(), LINE, ["private-ref"])):
        with pytest.raises(OldCallsUnavailable):
            await read
    assert "ClickHouse query failed" in caplog.text
    assert "secret-value" not in caplog.text and "private-ref" not in caplog.text


async def test_nothing_listening_is_a_failure(database, monkeypatch):
    async with server(monkeypatch, b""):
        pass
    with pytest.raises(OldCallsUnavailable):
        await old_calls.newest_by_id(scope(), LINE, limit=5)


async def test_values_and_login_stay_out_of_the_url_and_the_sql(database, monkeypatch):
    async with server(monkeypatch, _http('{"data": [], "rows": 0}')) as asked:
        await old_calls.by_ref(scope(pins={"customer": "pin-value"}), LINE, "private-ref")
    head, body = asked[0].split(b"\r\n\r\n", 1)
    first_line = head.split(b"\r\n")[0]
    # The whole answer or a failure, whatever the login's own settings say.
    assert b"result_overflow_mode=throw" in first_line and b"timeout_overflow_mode=throw" in first_line
    assert not any(word in first_line for word in (b"reader", b"private-ref", b"pin-value", b"SELECT"))
    sql = body.split(b'name="query"')[1].split(b"--")[0]
    assert b"FROM callrecord FINAL" in sql and b"private-ref" not in sql and b"pin-value" not in sql


async def test_a_slow_clickhouse_holds_no_connection_and_few_requests(database, monkeypatch):
    monkeypatch.setattr(clickhouse, "TIMEOUT_S", 0.5)
    async with server(monkeypatch, None) as asked:
        reads = [asyncio.create_task(old_calls.by_ref(scope(i), LINE, "ref")) for i in range(1, 13)]
        await asyncio.sleep(0.3)
        assert len(asked) == clickhouse._SLOTS
        if not infra_db._is_sqlite:
            assert infra_db._engine.pool.checkedout() == 0
        # The ones still waiting for a slot give up within the same bound.
        done = await asyncio.wait_for(asyncio.gather(*reads, return_exceptions=True), 2)
    assert {type(r) for r in done} == {OldCallsUnavailable}


EMPTY = _http('{"data": [], "rows": 0}')
MOST = old_calls._PER_TEAM + old_calls._WAITING_PER_TEAM   # reads of one team at once, those that wait included


def reads(count: int, org: int = 1) -> list[asyncio.Task]:
    return [asyncio.create_task(old_calls.by_id(scope(org), LINE, i + 1)) for i in range(count)]


async def until(condition) -> None:
    async with asyncio.timeout(5):
        while not condition():
            await asyncio.sleep(0.005)


@pytest.fixture
async def held(database, monkeypatch):
    """A ClickHouse that answers a query when the test lets it: the id each running one asks for, in
    order, with what lets it go."""
    running: dict[int, asyncio.Event] = {}

    async def query(_sql, params, **_limits):
        running[params["id"]] = asyncio.Event()
        await running[params["id"]].wait()
        return []

    async with server(monkeypatch, b""):
        monkeypatch.setattr(clickhouse, "query", query)
        yield running


async def test_a_burst_of_one_teams_reads_is_answered_whole(database, monkeypatch):
    async with server(monkeypatch, EMPTY) as asked:
        assert await asyncio.gather(*reads(MOST)) == [None] * MOST
    assert len(asked) == MOST


async def test_a_teams_reads_take_turns_in_the_order_they_came(held):
    burst = reads(6)
    for i in range(1, 7):
        await until(lambda i=i: i in held)
        assert len(held) <= i - 1 + old_calls._PER_TEAM
        held[i].set()
    assert await asyncio.gather(*burst) == [None] * 6 and list(held) == [1, 2, 3, 4, 5, 6]


async def test_a_team_with_too_many_waiting_reads_is_told_at_once(held):
    burst = reads(MOST + 3)
    await until(lambda: sum(t.done() for t in burst) == 3)
    assert [type(t.exception()) for t in burst[MOST:]] == [OldCallsUnavailable] * 3
    assert len(held) == old_calls._PER_TEAM
    for t in burst:
        t.cancel()
    await asyncio.gather(*burst, return_exceptions=True)


async def test_a_team_that_waits_does_not_hold_up_another(held):
    burst = reads(MOST)
    await until(lambda: len(held) == old_calls._PER_TEAM)
    other = asyncio.create_task(old_calls.by_id(scope(2), LINE, 1000))
    await until(lambda: 1000 in held)
    held[1000].set()
    assert await other is None and not any(t.done() for t in burst)
    for t in burst:
        t.cancel()
    await asyncio.gather(*burst, return_exceptions=True)


async def test_a_cancelled_read_frees_its_place(held):
    burst = reads(MOST)
    await until(lambda: len(held) == old_calls._PER_TEAM)
    burst[0].cancel()    # one that runs
    burst[2].cancel()    # the next in line
    await until(lambda: 4 in held)
    assert 3 not in held
    more = reads(2)      # and both may be asked again
    await asyncio.sleep(0.05)
    assert not any(t.done() for t in more)
    for t in (*burst, *more):
        t.cancel()
    await asyncio.gather(*burst, *more, return_exceptions=True)
    again = reads(1)
    held.clear()
    await until(lambda: 1 in held)
    held[1].set()
    assert await again[0] is None


async def test_a_turn_that_does_not_come_ends_within_the_reads_time(database, monkeypatch):
    monkeypatch.setattr(clickhouse, "TIMEOUT_S", 1)
    async with server(monkeypatch, None) as asked:
        burst, began = reads(MOST), asyncio.get_running_loop().time()
        done = await asyncio.gather(*burst, return_exceptions=True)
        took = asyncio.get_running_loop().time() - began
    assert {type(r) for r in done} == {OldCallsUnavailable}
    assert len(asked) == old_calls._PER_TEAM and took < 1.5


async def test_a_read_that_waited_and_then_hangs_ends_within_its_whole_time(database, monkeypatch):
    monkeypatch.setattr(clickhouse, "TIMEOUT_S", 2)
    clock = asyncio.get_running_loop().time
    async with server(monkeypatch, None) as asked:
        first = reads(old_calls._PER_TEAM)
        await until(lambda: len(asked) == old_calls._PER_TEAM)
        began = clock()
        last = asyncio.create_task(old_calls.by_id(scope(), LINE, 1000))
        await asyncio.sleep(0.6)
        assert len(asked) == old_calls._PER_TEAM
        first[0].cancel()
        with pytest.raises(OldCallsUnavailable):
            await last
        took = clock() - began
        await asyncio.gather(*first, return_exceptions=True)
    assert len(asked) == old_calls._PER_TEAM + 1   # it had its turn, and its query was sent
    assert 1.9 < took < 2.4


async def test_a_refusal_by_the_teams_limit_is_logged_apart_and_rarely(held, monkeypatch, caplog):
    clock = SimpleNamespace(now=100.0)
    monkeypatch.setattr(old_calls, "time", SimpleNamespace(monotonic=lambda: clock.now))
    monkeypatch.setattr(old_calls, "_refused_logged", {})
    monkeypatch.setattr(clickhouse, "TIMEOUT_S", 1)
    burst = reads(MOST + 3)
    await until(lambda: sum(t.done() for t in burst) == MOST + 3 - old_calls._PER_TEAM)
    clock.now += old_calls._REFUSED_LOG_EVERY_S
    late = reads(MOST - old_calls._PER_TEAM + 1)
    await until(lambda: late[-1].done())
    for t in (*burst, *late):
        t.cancel()
    await asyncio.gather(*burst, *late, return_exceptions=True)
    # An operator's alert counts "ClickHouse query failed": this limit must not raise it.
    assert [(r.name, r.getMessage()) for r in caplog.records if r.name.startswith("treg")] == [
        ("treg.old_calls", "event=old_calls_team_limit reason=too_many_waiting suppressed=0"),
        ("treg.old_calls", "event=old_calls_team_limit reason=waited_too_long suppressed=0"),
        ("treg.old_calls", "event=old_calls_team_limit reason=too_many_waiting suppressed=2")]


async def test_the_wait_is_part_of_the_reads_time(held, monkeypatch):
    given, real = [], clickhouse.query

    async def query(*args, timeout_s, **limits):
        given.append(timeout_s)
        return await real(*args, **limits)

    monkeypatch.setattr(clickhouse, "query", query)
    burst = reads(old_calls._PER_TEAM + 1)
    await until(lambda: len(held) == old_calls._PER_TEAM)
    await asyncio.sleep(0.3)
    held[1].set()
    await until(lambda: 3 in held)
    held[2].set(), held[3].set()
    await asyncio.gather(*burst)
    assert clickhouse.TIMEOUT_S * (1 - old_calls._WAIT_SHARE) < given[2] <= clickhouse.TIMEOUT_S - 0.29


# --- no free place for the login ---------------------------------------------------------------

NO_PLACE = _http("Code: 202. DB::Exception: secret-value", "500 Internal Server Error",
                 "X-ClickHouse-Exception-Code: 202\r\n")


@pytest.fixture
def messages(monkeypatch, caplog):
    """What the client logs, as if it had logged nothing before."""
    monkeypatch.setattr(clickhouse, "_waited", (None, 0, 0))
    return lambda: [r.getMessage() for r in caplog.records if r.name == "treg.clickhouse"]


@pytest.fixture
def longest_pauses(monkeypatch):
    """No jitter: with it a request can be under way just when the time ends, which is another failure."""
    monkeypatch.setattr(clickhouse, "random", SimpleNamespace(uniform=lambda _low, high: high))


async def test_a_query_without_a_free_place_is_sent_again(database, monkeypatch, messages):
    async with server(monkeypatch, lambda n: NO_PLACE if n < 4 else EMPTY) as asked:
        assert await old_calls.by_id(scope(), LINE, 1) is None
    assert len(asked) == 4 and messages() == ["event=clickhouse_no_free_place queries=1 refusals=3"]


async def test_a_place_that_never_comes_free_fails_within_the_reads_time(database, monkeypatch, messages, longest_pauses):
    monkeypatch.setattr(clickhouse, "TIMEOUT_S", 1)
    clock = asyncio.get_running_loop().time
    async with server(monkeypatch, NO_PLACE) as asked:
        began = clock()
        with pytest.raises(OldCallsUnavailable):
            await old_calls.by_id(scope(), LINE, 1)
        took = clock() - began
    assert 1 - clickhouse._MAX_PAUSE_S - 0.1 < took < 1.1
    assert len(asked) == 7   # the pauses grow: 25, 50, 100, 200, 250 and 250 ms
    assert messages()[1:] == ["ClickHouse query failed: HTTP 500, exception code 202"]


async def test_a_query_that_got_its_place_late_has_only_the_time_left(database, monkeypatch, messages):
    monkeypatch.setattr(clickhouse, "TIMEOUT_S", 1)
    clock = asyncio.get_running_loop().time
    async with server(monkeypatch, lambda n: NO_PLACE if n < 6 else None) as asked:
        began = clock()
        with pytest.raises(OldCallsUnavailable):
            await old_calls.by_id(scope(), LINE, 1)
        took = clock() - began
    assert len(asked) == 6 and 0.9 < took < 1.2
    assert messages()[1:] == ["ClickHouse query failed: TimeoutError"]


async def test_another_failure_is_not_tried_again(database, monkeypatch, messages):
    async with server(monkeypatch, FAILURES["error"]) as asked:
        with pytest.raises(OldCallsUnavailable):
            await old_calls.by_id(scope(), LINE, 1)
    assert len(asked) == 1 and messages() == ["ClickHouse query failed: HTTP 500, exception code 241"]


async def test_queries_that_wait_for_a_place_keep_their_slots(database, monkeypatch):
    async with server(monkeypatch, NO_PLACE) as asked:
        waiting = [asyncio.create_task(old_calls.by_id(scope(org), LINE, org)) for org in range(1, 9)]
        await until(lambda: len(asked) >= 5 * clickhouse._SLOTS)
        teams = {body.split(b'name="param_org_id"')[1].split(b"\r\n")[2] for body in asked}
        for t in waiting:
            t.cancel()
        await asyncio.gather(*waiting, return_exceptions=True)
    assert len(teams) == clickhouse._SLOTS


@pytest.fixture
def rounds(monkeypatch):
    """The queries that a job began, each with its own time."""
    monkeypatch.setattr(clickhouse, "JOB_TIMEOUT_S", 0.5)
    monkeypatch.setattr(clickhouse, "JOB_RETRY_S", 0)
    begun, real = [], clickhouse.query

    async def query(*args, **limits):
        begun.append(args)
        return await real(*args, **limits)

    monkeypatch.setattr(clickhouse, "query", query)
    return begun


async def test_a_job_that_found_no_place_in_its_time_does_not_begin_again(monkeypatch, rounds, longest_pauses):
    async with server(monkeypatch, NO_PLACE):
        with pytest.raises(clickhouse.ClickHouseBusy):
            await clickhouse.job_query("SELECT 1", {})
    assert len(rounds) == 1


@pytest.mark.parametrize("left_s", [0, 0.05], ids=["ended", "cut off"])
async def test_a_pause_that_outlasts_the_time_is_still_no_place(monkeypatch, rounds, messages, left_s):
    """The event loop is busy past the end of the time while a query pauses."""
    pauses, real = [], asyncio.sleep

    async def sleep(seconds):
        pauses.append(seconds)
        if len(pauses) == 2:
            time.sleep(clickhouse.JOB_TIMEOUT_S)
            seconds = left_s
        await real(seconds)

    async with server(monkeypatch, NO_PLACE) as asked:
        monkeypatch.setattr(clickhouse, "asyncio", SimpleNamespace(**{**vars(asyncio), "sleep": sleep}))
        with pytest.raises(clickhouse.ClickHouseBusy):
            await clickhouse.job_query("SELECT 1", {})
    assert len(rounds) == 1 and len(asked) == len(pauses) == 2
    assert messages()[1:] == ["ClickHouse query failed: HTTP 500, exception code 202"]


async def test_a_job_begins_again_after_any_other_failure(monkeypatch, rounds):
    async with server(monkeypatch, FAILURES["error"]):
        with pytest.raises(clickhouse.ClickHouseUnavailable):
            await clickhouse.job_query("SELECT 1", {})
    assert len(rounds) == clickhouse.JOB_TRIES
    rounds.clear()
    async with server(monkeypatch, lambda n: NO_PLACE if n % 2 else None):   # refused, then no answer
        with pytest.raises(clickhouse.ClickHouseUnavailable):
            await clickhouse.job_query("SELECT 1", {})
    assert len(rounds) == clickhouse.JOB_TRIES


async def test_a_job_cancelled_while_it_waits_for_a_place_is_cancelled(monkeypatch, rounds):
    monkeypatch.setattr(clickhouse, "JOB_TIMEOUT_S", 5)
    monkeypatch.setattr(clickhouse, "_PAUSE_S", 1)
    monkeypatch.setattr(clickhouse, "_MAX_PAUSE_S", 1)
    async with server(monkeypatch, NO_PLACE) as asked:
        job = asyncio.create_task(clickhouse.job_query("SELECT 1", {}))
        await until(lambda: asked)
        await asyncio.sleep(0.2)
        job.cancel()
        with pytest.raises(asyncio.CancelledError):
            await job
    assert len(rounds) == len(asked) == 1


async def test_waits_for_a_place_are_logged_rarely(database, monkeypatch, messages):
    clock = SimpleNamespace(now=100.0)
    monkeypatch.setattr(clickhouse, "time", SimpleNamespace(monotonic=lambda: clock.now))
    async with server(monkeypatch, lambda n: NO_PLACE if n % 3 else EMPTY):   # each is refused twice
        for wait in (0, 0, 0, clickhouse._WAITED_LOG_EVERY_S):
            clock.now += wait
            await old_calls.by_id(scope(), LINE, 1)
    assert messages() == ["event=clickhouse_no_free_place queries=1 refusals=2",
                          "event=clickhouse_no_free_place queries=3 refusals=6"]


@needs_clickhouse
async def test_reads_wait_for_the_place_of_a_login_with_one(database, ch, clickhouse_login, messages):
    name, url = clickhouse_login
    _admin(f"ALTER USER {name} SETTINGS readonly = 2, max_concurrent_queries_for_user = 1")
    try:
        async with httpx.AsyncClient(auth=(name, "reader"), timeout=10) as client:
            running = asyncio.create_task(client.post(url, content="SELECT sleep(1)"))
            await asyncio.sleep(0.3)
            assert await asyncio.gather(*reads(6)) == [None] * 6
            assert (await running).status_code == 200
    finally:
        _admin(f"ALTER USER {name} SETTINGS readonly = 2")
    assert messages() and all(m.startswith("event=clickhouse_no_free_place") for m in messages())


# --- configuration ----------------------------------------------------------------------------

GOOD = {"old_calls_url": "https://ch.example.com:8443", "old_calls_user": "u", "old_calls_password": "hunter2",
        "old_calls_after_days": 14}


@pytest.mark.parametrize("change", [
    {}, {"callrecord_retention_days": 14}, {"callrecord_retention_days": 0}, {"old_calls_url": "", "old_calls_after_days": 0}])
def test_a_whole_configuration_is_accepted(change):
    Settings(_env_file=None, **{**GOOD, **change})


@pytest.mark.parametrize("change", [
    {"callrecord_retention_days": 13}, {"old_calls_after_days": 0}, {"old_calls_user": ""}, {"old_calls_url": ""},
    {"old_calls_url": "https://u:hunter2@ch.example.com"}, {"old_calls_url": "ch.example.com:8443"},
    {"old_calls_url": "https://ch.example.com/?password=hunter2"}])
def test_a_configuration_that_would_lose_calls_or_leak_is_refused(change):
    with pytest.raises(ValidationError) as caught:
        Settings(_env_file=None, **{**GOOD, **change})
    assert "hunter2" not in str(caught.value)


def test_not_configured_has_no_line():
    assert old_calls.line() is None


# --- the customer's reads ---------------------------------------------------------------------
#
# Each walk is taken three times: from this database alone, then across the line while this database
# still has the old calls, then after they were dropped here. All three must be the same.


@pytest.fixture
async def team(clients):
    org_id = (await clients.get("/orgs")).json()[0]["org_id"]
    await made(org_id, SINCE)
    return org_id


async def made(org_id: int, at: datetime) -> None:
    async with session_maker() as db:
        await db.execute(update(Org).where(Org.id == org_id).values(created_at=at))
        await db.commit()


def _off(monkeypatch) -> None:
    monkeypatch.setattr(get_settings(), "old_calls_url", "")


async def the_same_on_both_sides(monkeypatch, ch: str, read) -> object:
    url = get_settings().old_calls_url
    _off(monkeypatch)
    alone = await read()
    await copy(ch)
    monkeypatch.setattr(get_settings(), "old_calls_url", url)
    assert await read() == alone, "while both have the old calls"
    await drop_old_calls()
    assert await read() == alone, "once only ClickHouse has them"
    return alone


async def feed(client, **params) -> list[list]:
    """Every page of the feed."""
    pages, before = [], None
    while True:
        r = await client.get("/activity", params={**params, **({"before": before} if before else {})})
        assert r.status_code == 200, r.text
        page = r.json()
        assert "old_records" not in page
        pages.append(page["rows"])
        before = page["next"]
        if before is None:
            return pages


def run(org: int, at: float, **extra) -> RunRecord:
    return RunRecord(**{"org_id": org, "user_email": "a@example.com", "bundle_name": "sh", "argv": ["x"],
                        "exit_code": 0, "duration_ms": 5, "created_at": LINE + timedelta(seconds=at), **extra})


def grant(org: int, at: float, **extra) -> CallRecord:
    return call(org, at, **{"kind": "local_run", "method": "GRANT", "path": "gh pr list", **extra})


def around_the_line(org: int, other: int) -> list:
    """Rows of every source on both sides, ties on both, ids out of time order across the line."""
    key = {"api_key_id": 7}
    return [call(org, 5, **key), call(org, -40, **key), run(org, -40), grant(org, -40, **key), call(org, -40),
            call(org, -50), run(org, -45, **key), call(org, 0), call(org, -0.000001, **key), call(org, 0, **key),
            grant(org, 0), run(org, 0), run(org, -0.000001), call(org, -86400 * 40, **key), call(org, 60, **key),
            call(org, -30, kind="async_poll"), call(org, -30, kind="local_run", method="REPORT"),
            call(org, -20, tags={"customer": "a"}), call(org, 20, tags={"customer": "a"}),
            call(org, -20, tags={"customer": "b"}), call(other, -20, **key), call(other, 20, **key), run(org, -90)]


@needs_clickhouse
@pytest.mark.parametrize("limit", [1, 2, 3, 7, 100])
@pytest.mark.parametrize("params", [{}, {"api_key_id": 7}])
async def test_the_feed_is_the_same_across_the_line(clients, team, ch, monkeypatch, limit, params):
    await seed_teams(team + 1)
    await store(*around_the_line(team, team + 1))
    pages = await the_same_on_both_sides(monkeypatch, ch, lambda: feed(clients, limit=limit, **params))
    rows = [(r["source"], r["id"]) for page in pages for r in page]
    assert len(rows) == len(set(rows)) == (8 if params else 19)


@needs_clickhouse
async def test_a_pinned_reader_walks_only_its_pin_across_the_line(clients, team, ch, monkeypatch):
    await store(*around_the_line(team, team))
    token = await _mint_agent(clients, team, "a", role="viewer", pinned_tags={"customer": "a"})
    clients.headers["X-Treg-Token"] = token
    pages = await the_same_on_both_sides(monkeypatch, ch, lambda: feed(clients, limit=1))
    assert [r["tags"] for page in pages for r in page] == [{"customer": "a"}] * 2


@needs_clickhouse
@pytest.mark.parametrize("recent, old", [(0, 5), (4, 5), (4, 0), (4, 1), (3, 1), (5, 5), (0, 0)])
async def test_a_page_may_be_full_exactly_at_the_line(clients, team, ch, monkeypatch, recent, old):
    await store(*(call(team, i) for i in range(recent)), *(call(team, -1 - i) for i in range(old)))
    pages = await the_same_on_both_sides(monkeypatch, ch, lambda: feed(clients, limit=4))
    assert sum(map(len, pages)) == recent + old


async def test_a_feed_page_without_old_rows_never_asks_clickhouse(clients, team, monkeypatch):
    await store(*(call(team, i) for i in range(4)), run(team, -5))
    async with server(monkeypatch, FAILURES["error"]) as asked:
        for limit in (3, 4):   # at 4 the old run alone says that there is a next page
            page = (await clients.get("/activity", params={"limit": limit})).json()
            assert (len(page["rows"]), page["next"] is None, "old_records" in page) == (limit, False, False)
    assert asked == []


async def test_a_feed_without_clickhouse_keeps_its_recent_rows_and_can_be_retried(clients, team, failing):
    await store(*(call(team, i) for i in range(3)), run(team, 1), run(team, -5), call(team, -9))
    first = (await clients.get("/activity")).json()
    assert [r["created_at"] >= LINE.isoformat() for r in first["rows"]] == [True] * 4
    assert first["old_records"] == old_calls.UNAVAILABLE and first["next"]
    again = (await clients.get("/activity", params={"before": first["next"]})).json()
    assert (again["rows"], again["old_records"]) == ([], old_calls.UNAVAILABLE) and again["next"]


@needs_clickhouse
@pytest.mark.parametrize("recent, limit", [(3, 100), (0, 100), (4, 4), (6, 4)])
async def test_the_feed_goes_on_where_an_outage_stopped_it(clients, team, ch, monkeypatch, recent, limit):
    await store(*(call(team, i) for i in range(recent)), run(team, -5), call(team, -5), call(team, -9), run(team, -12))
    await copy(ch)
    whole = [r for page in await feed(clients, limit=limit) for r in page]
    address, rows, before = get_settings().old_calls_url, [], None
    monkeypatch.setattr(get_settings(), "old_calls_url", "http://127.0.0.1:1")
    for up in (False, False, True, False, False, True, True, True):
        monkeypatch.setattr(get_settings(), "old_calls_url", address if up else "http://127.0.0.1:1")
        page = (await clients.get("/activity", params={"limit": limit, **({"before": before} if before else {})})).json()
        rows += page["rows"]
        before = page["next"]
        if before is None:
            break
    assert before is None and rows == whole


async def listed(client, **params) -> list[list]:
    """Every page of `/calls`."""
    pages, before = [], None
    while True:
        r = await client.get("/calls", params={**params, **({"before_id": before} if before else {})})
        assert r.status_code == 200, r.text
        pages.append(r.json())
        if len(pages[-1]) < params.get("limit", 50):
            return pages
        before = pages[-1][-1]["id"]


@needs_clickhouse
@pytest.mark.parametrize("limit", [1, 2, 3, 100])
@pytest.mark.parametrize("params", [{}, {"api_key_id": 7}])
async def test_the_call_list_is_the_same_across_the_line(clients, team, ch, monkeypatch, limit, params):
    await seed_teams(team + 1)
    await store(*around_the_line(team, team + 1), call(team, 7200, **params), call(team, 7300, **params))
    pages = await the_same_on_both_sides(monkeypatch, ch, lambda: listed(clients, limit=limit, **params))
    ids = [r["id"] for page in pages for r in page]
    assert ids == sorted(set(ids), reverse=True) and len(ids) == (9 if params else 17)


@needs_clickhouse
async def test_a_pinned_reader_lists_only_its_pin(clients, team, ch, monkeypatch):
    await store(*around_the_line(team, team))
    clients.headers["X-Treg-Token"] = await _mint_agent(clients, team, "a", role="viewer", pinned_tags={"customer": "a"})
    pages = await the_same_on_both_sides(monkeypatch, ch, lambda: listed(clients, limit=1))
    assert [r["tags"] for page in pages for r in page] == [{"customer": "a"}] * 2


@needs_clickhouse
async def test_a_window_of_days_crosses_the_line(clients, team, ch, monkeypatch):
    monkeypatch.setattr(call_history, "day_start_utc", lambda: TODAY)
    await store(*(call(team, -86400 * day + 1) for day in (3, 2, 1)), call(team, 1))

    async def windows() -> list[int]:
        return [len((await clients.get("/calls", params={"days": days})).json())
                for days in (DAYS + 1, DAYS + 2, DAYS + 3, 365)]

    assert await the_same_on_both_sides(monkeypatch, ch, windows) == [1, 2, 3, 4]


async def test_a_call_list_without_old_calls_never_asks_clickhouse(clients, team, monkeypatch):
    monkeypatch.setattr(call_history, "day_start_utc", lambda: TODAY)
    monkeypatch.setattr(call_history, "utcnow_naive", lambda: TODAY)
    await store(EndUser(org_id=team, external_id="ann"), *(call(team, 7200 + i) for i in range(3)))
    async with server(monkeypatch, FAILURES["error"]) as asked:
        assert len((await clients.get("/calls", params={"limit": 3})).json()) == 3
        assert len((await clients.get("/calls", params={"days": DAYS + 1})).json()) == 3
        assert (await clients.get("/calls", headers={"X-Treg-End-User": "ann"})).json() == []
    assert asked == []


def _unavailable(r) -> None:
    assert (r.status_code, r.json()) == (503, {"detail": old_calls.UNAVAILABLE}), r.text
    assert int(r.headers["Retry-After"]) > 0


async def test_a_call_list_that_lacks_its_old_calls_is_not_given(clients, team, failing):
    await store(call(team, 1))
    _unavailable(await clients.get("/calls"))


async def test_waiting_for_clickhouse_takes_no_report_slot(clients, team, monkeypatch):
    async with server(monkeypatch, None) as asked:
        monkeypatch.setattr(clickhouse, "TIMEOUT_S", 1)
        # Some wait for ClickHouse, the others for their team's turn.
        waiting = [asyncio.create_task(clients.get("/calls"))
                   for _ in range(old_calls._PER_TEAM + infra_db._REPORT_SLOTS)]
        await until(lambda: old_calls._teams and old_calls._teams[team].reads == len(waiting))
        assert len(asked) <= old_calls._PER_TEAM
        assert infra_db._report_slots()._value == infra_db._REPORT_SLOTS
        if not infra_db._is_sqlite:
            assert infra_db._engine.pool.checkedout() == infra_db._admin_engine.pool.checkedout() == 0
        for r in await asyncio.gather(*waiting):
            _unavailable(r)


@pytest.fixture
def archived(monkeypatch):
    """Every answer an archive pointer names is on file, and says which it is."""
    async def resolve(key_hash, content_hash, **_):
        return {"stored": True, "request": None, "response": {
            "status_code": 200, "media_type": "application/json", "body_text": json.dumps([key_hash, content_hash]),
            "size_bytes": 2}}

    monkeypatch.setattr(archive, "resolve_result", resolve)


def routed(org: int, ref: str, at: float, children: list[float], **extra) -> list[CallRecord]:
    """A routed call at `at` and its attempts, the last of which served it."""
    refs = [f"{ref}:r{i}" for i in range(len(children))]
    kids = [call(org, when, call_ref=child, endpoint_id=f"serp.{i}", provider="serp", credential_tier="platform",
                 duration_ms=1000, archive_key_hash=f"k-{child}", archive_content_hash=f"c-{child}", **extra)
            for i, (child, when) in enumerate(zip(refs, children, strict=True))]
    return [*kids, call(org, at, call_ref=ref, endpoint_id="treg.search", credential_tier="routed",
                        served_call_ref=refs[-1], served_content_hash=f"c-{refs[-1]}", **extra)]


@needs_clickhouse
@pytest.mark.parametrize("at, children", [
    (-5, [-20, -10]),                              # all old
    (5, [-20, -10]), (5, [-10, 1]), (5, [0, 1]),   # the run crossed the line, or began at it
    (3500, [-60, 3400]),
    (5, [1, 2]),
])
async def test_a_routed_call_finds_its_children_on_either_side(clients, team, ch, monkeypatch, archived, at, children):
    await store(*routed(team, "aa", at, children), call(team, -10, call_ref="aab:r0"), call(team, -10, call_ref="aa"[:1]))

    async def result() -> dict:
        r = await clients.get("/calls/aa/result")
        assert r.status_code == 200, r.text
        return r.json()

    found = await the_same_on_both_sides(monkeypatch, ch, result)
    assert [c["call_ref"] for c in found["children"]] == ["aa:r0", "aa:r1"]
    assert found["served_call_ref"] == "aa:r1"
    assert json.loads(found["response"]["body_text"]) == ["k-aa:r1", "c-aa:r1"]


@needs_clickhouse
async def test_one_old_call_reads_the_same_by_id_and_by_reference(clients, team, ch, monkeypatch, archived):
    await seed_teams(team + 1)
    await store(EndUser(org_id=team, external_id="ann"))
    old = [call(team, -60, call_ref="mine", credential_tier="platform", archive_key_hash="k", archive_content_hash="c",
                tags={"customer": "a"}),
           call(team, -60, call_ref="b", tags={"customer": "b"}), call(team + 1, -60, call_ref="theirs"), call(None, -60)]
    await store(*old)
    pinned = {"X-Treg-Token": await _mint_agent(clients, team, "a", role="viewer", pinned_tags={"customer": "a"})}

    async def answers() -> list:
        out = []
        for headers in ({}, pinned, {"X-Treg-End-User": "ann"}):
            for row in old:
                for name in filter(None, (str(row.id), row.call_ref)):
                    r = await clients.get(f"/calls/{name}/result", headers=headers)
                    out.append((headers, row.call_ref, r.status_code, r.json()))
        return out

    found = await the_same_on_both_sides(monkeypatch, ch, answers)
    assert [(bool(h), ref) for h, ref, status, _ in found if status == 200] == [
        (False, "mine"), (False, "mine"), (False, "b"), (False, "b"), (True, "mine"), (True, "mine")]
    assert json.loads(found[0][3]["response"]["body_text"]) == ["k", "c"]


@needs_clickhouse
async def test_an_erased_answer_is_not_read_again(clients, team, ch, archived):
    await store(call(team, -60, call_ref="gone", credential_tier="platform", archive_key_hash="k", archive_content_hash="c"))
    await copy(ch)
    assert (await clients.get("/calls/gone/result")).json()["stored"] is True
    await store(CallRecordRemoval(org_id=team, call_ref="gone", trimmed=True))
    body = (await clients.get("/calls/gone/result")).json()
    assert (body["stored"], body["path"]) == (False, "https://api.example.com")


async def test_a_result_that_may_be_old_is_no_404_while_clickhouse_fails(clients, team, failing):
    await store(call(team, 60, call_ref="recent"), *routed(team, "aa", 5, [1]))
    assert (await clients.get("/calls/recent/result")).status_code == 200
    for name in ("unknown", "999999"):
        _unavailable(await clients.get(f"/calls/{name}/result"))


async def test_a_routed_result_never_lacks_its_old_children(clients, team, failing):
    await store(call(team, 5, call_ref="aa", credential_tier="routed"))   # its first attempt is not here
    _unavailable(await clients.get("/calls/aa/result"))


@needs_clickhouse
async def test_one_old_call_and_its_ledger_read_the_same(clients, team, ch, monkeypatch):
    await seed_teams(team + 1)
    await store(EndUser(org_id=team, external_id="ann"),
                *(LedgerEntry(id=f"e{i}", org_id=team, kind=kind, amount_micro=-5, call_id=ref, meta={"tags": {"customer": "a"}},
                              created_at=LINE - timedelta(seconds=60 - i))
                  for i, (kind, ref) in enumerate([("reserve", "mine"), ("settle", "mine"), ("settle", "shed")])))
    await store(call(team, -59, call_ref="mine", tags={"customer": "a"}), call(team, -60, call_ref="b", tags={"customer": "b"}),
                call(team + 1, -60, call_ref="theirs"), call(team, 5, call_ref="recent"))
    pinned = {"X-Treg-Token": await _mint_agent(clients, team, "a", role="viewer", pinned_tags={"customer": "a"})}

    async def answers() -> list:
        return [(r.status_code, r.json()) for headers in ({}, pinned, {"X-Treg-End-User": "ann"})
                for ref in ("mine", "b", "theirs", "recent", "shed", "unknown")
                for r in [await clients.get(f"/calls/{ref}", headers=headers)]]

    found = await the_same_on_both_sides(monkeypatch, ch, answers)
    assert [status for status, _ in found] == [200, 200, 404, 200, 200, 404] + [200, 404, 404, 404, 200, 404] + [404] * 6
    assert (found[0][1]["call"]["tags"], found[0][1]["charged_micro"], found[4][1]["call"]) == ({"customer": "a"}, 5, None)


async def test_one_call_that_may_be_old_is_no_404_while_clickhouse_fails(clients, team, failing):
    await store(call(team, 60, call_ref="recent"),
                LedgerEntry(id="old", org_id=team, kind="settle", amount_micro=-1, call_id="old", created_at=LINE),
                LedgerEntry(id="late", org_id=team, kind="settle", amount_micro=-1, call_id="late", created_at=TODAY),
                LedgerEntry(id="new", org_id=team, kind="reserve", amount_micro=-1, call_id="new", created_at=TODAY))
    assert (await clients.get("/calls/recent")).status_code == 200
    # What was set aside for it shows that this one is recent and only its row is missing.
    assert (await clients.get("/calls/new")).json()["call"] is None
    for ref in ("unknown", "old", "late"):
        _unavailable(await clients.get(f"/calls/{ref}"))


@needs_clickhouse
@pytest.mark.parametrize("limit", [1, 4, 5, 6, 100])
@pytest.mark.parametrize("params", [{}, {"api_key_id": 7}])
async def test_the_run_list_is_the_same_across_the_line(clients, team, ch, monkeypatch, limit, params):
    await seed_teams(team + 1)
    await store(*around_the_line(team, team + 1), grant(team, 30, **params), grant(team, -80, **params),
                grant(team + 1, -80), grant(team, -80, tags={"customer": "a"}))

    async def runs() -> list:
        r = await clients.get("/runs", params={"limit": limit, **params})
        assert r.status_code == 200, r.text
        return r.json()

    found = await the_same_on_both_sides(monkeypatch, ch, runs)
    assert len(found) == min(limit, 4 if params else 10)


async def test_the_run_list_asks_clickhouse_only_for_what_it_lacks(clients, team, monkeypatch):
    await store(grant(team, 1), run(team, 2), call(team, 3))
    async with server(monkeypatch, FAILURES["error"]) as asked:
        assert len((await clients.get("/runs", params={"limit": 2})).json()) == 2
        assert asked == []
        _unavailable(await clients.get("/runs", params={"limit": 3}))


@needs_clickhouse
@pytest.mark.parametrize("at, children", [(-5, [-20, -10, -6]), (5, [-20, -10, 1]), (5, [-20, -10, -6])])
async def test_an_old_routed_call_is_reviewed_and_marked_as_a_recent_one(clients, team, ch, monkeypatch, at, children):
    kids = routed(team, "aa", at, children, tags={"customer": "a"})
    kids[2].status_code = 500                      # the last attempt failed: the one before it answered
    poll = call(team, -5.5, call_ref="aa:r1:p1", endpoint_id="serp.job", provider="serp", credential_tier="platform")
    await store(*kids, poll, call(team, -30, call_ref="other", tags={"customer": "b"}))
    pinned = {"X-Treg-Token": await _mint_agent(clients, team, "a", role="viewer", pinned_tags={"customer": "a"})}
    await copy(ch)
    await drop_old_calls()

    r = await clients.post("/reviews", json={"call_id": "aa", "usefulness": "useful"}, headers=pinned)
    assert r.status_code == 201, r.text
    assert (await clients.post("/reviews", json={"call_id": "other", "usefulness": "useful"}, headers=pinned)).status_code == 404
    mark = {"call_id": "aa", "basis": "impression", "items": [{"index": 0, "verdict": "correct"}]}
    for evidence, headers in (("aa", {}), ("other", {}), ("nobody", {}), ("other", pinned)):
        r = await clients.post("/marks", json={**mark, "evidence_call_id": evidence}, headers=headers)
        assert r.status_code == 201, r.text
    r = await clients.post("/feedback", json={"category": "other", "message": "m", "call_ids": ["other", "aa", "nobody"]})
    pinned_report = await clients.post("/feedback", headers=pinned, json={
        "category": "other", "message": "m", "call_ids": ["other", "aa"]})
    assert (r.status_code, pinned_report.status_code) == (201, 201)
    async with session_maker() as db:
        review = (await db.execute(select(CallReview))).scalar_one()
        marks = (await db.execute(select(CallMark).order_by(CallMark.id))).scalars().all()
        reports = (await db.execute(select(Feedback).order_by(Feedback.id))).scalars().all()
    assert (review.endpoint_id, review.provider, review.routed_via) == ("serp.1", "serp", "treg.search")
    assert [m.evidence_verified for m in marks] == [True, True, False, False]
    assert [f.verified_call_ids for f in reports] == [["other", "aa"], ["aa"]]


async def test_nothing_is_recorded_about_a_call_that_cannot_be_looked_up(clients, team, failing):
    await store(call(team, 5, call_ref="recent", endpoint_id="serp.0", provider="serp", credential_tier="platform"))
    mark = {"basis": "impression", "items": [{"index": 0, "verdict": "correct"}]}
    for path, body in (("/reviews", {"call_id": "old", "usefulness": "useful"}), ("/marks", {"call_id": "old", **mark}),
                       ("/marks", {"call_id": "recent", "evidence_call_id": "old", **mark}),
                       ("/feedback", {"category": "other", "message": "m", "call_ids": ["old"]})):
        _unavailable(await clients.post(path, json=body))
    async with session_maker() as db:
        for table in (CallReview, CallMark, Feedback):
            assert (await db.execute(select(table))).first() is None
    for path, body in (("/reviews", {"call_id": "recent", "usefulness": "useful"}), ("/marks", {"call_id": "recent", **mark}),
                       ("/feedback", {"category": "other", "message": "m", "call_ids": ["recent"]})):
        assert (await clients.post(path, json=body)).status_code == 201


@pytest.mark.skipif(infra_db._is_sqlite, reason="SQLite shares one connection")
async def test_no_request_holds_a_connection_while_clickhouse_answers(clients, team, monkeypatch):
    await store(call(team, 5, call_ref="aa", endpoint_id="treg.search", credential_tier="routed"))
    mark = {"call_id": "aa", "basis": "impression", "items": [{"index": 0, "verdict": "correct"}], "evidence_call_id": "old"}
    held, engines = [], (infra_db._engine, infra_db._admin_engine)

    async def look(*_args, **_kwargs):
        held.append(sum(engine.pool.checkedout() for engine in engines))
        raise clickhouse.ClickHouseUnavailable

    async with server(monkeypatch, b""):
        monkeypatch.setattr(clickhouse, "query", look)
        for ask in (clients.get("/activity"), clients.get("/calls"), clients.get("/runs"), clients.get("/calls/old"),
                    clients.get("/calls/old/result"), clients.get("/calls/aa/result"), clients.post("/marks", json=mark),
                    clients.post("/reviews", json={"call_id": "aa", "usefulness": "useful"}),
                    clients.post("/reviews", json={"call_id": "old", "usefulness": "useful"}),
                    clients.post("/feedback", json={"category": "other", "message": "m", "call_ids": ["old"]})):
            await ask
    assert held == [0] * 10



LISTS = {"/activity": lambda r: r["rows"], "/calls": lambda r: r, "/runs": lambda r: r}


@needs_clickhouse
@pytest.mark.parametrize("path", LISTS)
async def test_a_list_does_not_go_back_before_the_team(clients, team, ch, path):
    await store(grant(team, -120), grant(team, -60))
    await copy(ch)
    await made(team, LINE - timedelta(seconds=90))
    assert len(LISTS[path]((await clients.get(path)).json())) == 1


@pytest.mark.parametrize("path", LISTS)
async def test_a_team_made_after_the_line_does_not_depend_on_clickhouse(clients, team, monkeypatch, path):
    await made(team, LINE)
    await store(grant(team, 60))
    async with server(monkeypatch, FAILURES["error"]) as asked:
        r = await clients.get(path)
    assert (r.status_code, len(LISTS[path](r.json())), asked) == (200, 1, [])
    assert path != "/activity" or (r.json()["next"], "old_records" in r.json()) == (None, False)


SINGLES = ["/calls/{}", "/calls/{}/result"]


@needs_clickhouse
@pytest.mark.parametrize("path", SINGLES)
async def test_one_call_from_before_the_team_is_not_found(clients, team, ch, path):
    await store(call(team, -120, call_ref="left"), call(team, -60, call_ref="mine"))
    await copy(ch)
    await drop_old_calls()
    await made(team, LINE - timedelta(seconds=90))
    assert [(await clients.get(path.format(ref))).status_code for ref in ("left", "mine")] == [404, 200]


@pytest.mark.parametrize("path", SINGLES)
async def test_a_team_made_after_the_line_gets_its_404_while_clickhouse_fails(clients, team, monkeypatch, path):
    await made(team, LINE)
    async with server(monkeypatch, FAILURES["error"]) as asked:
        assert (await clients.get(path.format("unknown"))).status_code == 404
    assert asked == []


# A tool that needs an old call, and its field for the HTTP status.
MCP_READS = [("call_result", {}, "status"), ("call_result", {"call_id": "old"}, "status"),
             ("review", {"call_id": "old", "usefulness": "useful"}, "status_code"),
             ("mark", {"call_id": "old", "basis": "impression", "items": [{"index": 0, "verdict": "wrong"}]},
              "status_code"),
             ("feedback", {"category": "other", "message": "m", "call_ids": ["old"]}, "status_code")]


@pytest.mark.parametrize("tool, arguments, status", MCP_READS)
async def test_an_mcp_tool_says_when_to_ask_again(clients, team, monkeypatch, tool, arguments, status):
    async with server(monkeypatch, FAILURES["error"]), paired_mcp_session() as session:
        await _rpc(session, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                           "clientInfo": {"name": "test", "version": "1"}},
                   clients.headers["X-Treg-Token"], path="/mcp/")
        r = await _rpc(session, "tools/call", {"name": tool, "arguments": arguments},
                       clients.headers["X-Treg-Token"], path="/mcp/")
    result = r.json()["result"]
    assert result["isError"] is True
    said = result["structuredContent"]
    assert (said["detail"], said[status], said["retry_after"]) == (
        old_calls.UNAVAILABLE, 503, str(old_calls.RETRY_AFTER_S))


async def spent(org: int) -> list[int]:
    """What is used of the team's feedback and mark allowances."""
    async with session_maker() as db:
        rows = [await db.get(Ephemeral, (name, str(org))) for name in (feedback.RATE_NAMESPACE, feedback.MARK_NAMESPACE)]
        return [len(row.v["hits"]) if row else 0 for row in rows]


def naming(ref: str) -> list[tuple[str, dict]]:
    """A report and a mark of a recent call that name `ref` as evidence."""
    return [("/feedback", {"category": "other", "message": "m", "call_ids": [ref]}),
            ("/marks", {"call_id": "recent", "evidence_call_id": ref, "basis": "impression",
                        "items": [{"index": 0, "verdict": "correct"}]})]


@needs_clickhouse
async def test_a_503_spends_no_allowance_and_a_saved_row_spends_one(clients, team, ch, monkeypatch):
    await store(call(team, 5, call_ref="recent", endpoint_id="serp.0", provider="serp", credential_tier="platform"),
                call(team, -60, call_ref="old"))
    await copy(ch)
    url = get_settings().old_calls_url
    async with server(monkeypatch, FAILURES["error"]):
        for path, body in naming("old") * 2:
            _unavailable(await clients.post(path, json=body))
        _unavailable(await clients.post("/reviews", json={
            "call_id": "old", "usefulness": "useful", "rows": [{"index": 0, "verdict": "wrong"}]}))
    assert await spent(team) == [0, 0]
    _configure(monkeypatch, url, ch)
    for path, body in naming("old"):
        assert (await clients.post(path, json=body)).status_code == 201
    assert await spent(team) == [1, 1]


async def test_a_team_out_of_allowance_does_not_ask_clickhouse(clients, team, monkeypatch):
    await store(call(team, 5, call_ref="recent", endpoint_id="serp.0", provider="serp", credential_tier="platform"))
    monkeypatch.setattr(feedback, "RATE_MAX", 0)
    monkeypatch.setattr(feedback, "MARK_RATE_MAX", 0)
    async with server(monkeypatch, FAILURES["error"]) as asked:
        for path, body in naming("old"):
            assert (await clients.post(path, json=body)).status_code == 429
    assert asked == []


@needs_clickhouse
async def test_evidence_that_is_old_is_not_taken_from_this_database(clients, team, ch, monkeypatch):
    """It is still here, and not there: the answer is the one after the rows are dropped."""
    await store(call(team, 5, call_ref="recent", endpoint_id="serp.0", provider="serp", credential_tier="platform"),
                call(team, -60, call_ref="old"))
    for path, body in naming("old"):
        assert (await clients.post(path, json=body)).status_code == 201
    async with session_maker() as db:
        assert (await db.execute(select(CallMark.evidence_verified))).scalar_one() is False
        assert (await db.execute(select(Feedback.verified_call_ids))).scalar_one() == []


@pytest.mark.parametrize("ref", ["sf1_ref", "waiting"])
async def test_evidence_that_cannot_be_old_needs_no_clickhouse(clients, team, monkeypatch, ref):
    """A sponsored call, and a recent one whose row is not written yet: neither is verified."""
    await store(call(team, 5, call_ref="recent", endpoint_id="serp.0", provider="serp", credential_tier="platform"),
                LedgerEntry(id="e", org_id=team, kind="reserve", amount_micro=-1, call_id="waiting", created_at=LINE))
    [_, (path, mark)] = naming(ref)
    async with server(monkeypatch, FAILURES["error"]) as asked:
        assert (await clients.post(path, json=mark)).status_code == 201
        assert asked == []
    async with session_maker() as db:
        assert (await db.execute(select(CallMark.evidence_verified))).scalar_one() is False


@needs_clickhouse
async def test_what_a_deleted_team_left_is_no_evidence(clients, team, ch):
    await store(call(team, 5, call_ref="recent", endpoint_id="serp.0", provider="serp", credential_tier="platform"),
                call(team, -120, call_ref="left"))
    await copy(ch)
    await drop_old_calls()
    await made(team, LINE - timedelta(seconds=90))
    assert (await clients.post("/reviews", json={"call_id": "left", "usefulness": "useful"})).status_code == 404
    for path, body in naming("left"):
        assert (await clients.post(path, json=body)).status_code == 201
    async with session_maker() as db:
        assert (await db.execute(select(CallMark.evidence_verified))).scalar_one() is False
        assert (await db.execute(select(Feedback.verified_call_ids))).scalar_one() == []


@needs_clickhouse
async def test_the_check_counts_differences_and_shows_no_call(clients, team, ch, capsys):
    await seed_teams(team + 1)
    await made(team + 1, SINCE)
    await store(*around_the_line(team, team + 1), *routed(team, "aa", -5, [-20, -10], tags={"customer": "private-tag"}))
    await copy(ch)

    async def check(**args) -> tuple[int, dict]:
        code = await worker._admin_old_calls_check(SimpleNamespace(**{"org": None, "teams": 20, "limit": 200, **args}))
        return code, json.loads(capsys.readouterr().out)

    code, same = await check()
    assert (code, same["different_fields"], same["missing"], same["teams"]) == (0, {}, 0, 2) and same["calls"] > 20
    async with session_maker() as db:
        changed = (await db.execute(select(CallRecord).where(CallRecord.call_ref == "aa"))).scalar_one()
        changed.cost_charged_micro, changed.path, changed.end_user_id = 99, "private-path", 5
        await db.commit()
    await store(call(team, -2, call_ref="private-ref"))
    code, result = await check(org=[team])
    assert (code, result["teams"], set(result["different_fields"])) == (1, 1, {"cost_charged_micro", "path", "end_user_id"})
    assert result["missing"] > 0 and "private" not in json.dumps(result)
    await made(team, LINE - timedelta(seconds=15))
    code, result = await check(org=[team])
    assert (code, result["before_team"]) == (1, 1)


@needs_clickhouse
@pytest.mark.parametrize("is_demo", [False, True])
async def test_the_check_expects_calls_from_before_a_demo_team_alone(clients, team, ch, capsys, is_demo):
    await store(call(team, -120), call(team, -60))
    await copy(ch)
    await made(team, LINE - timedelta(seconds=90))
    async with session_maker() as db:
        await db.execute(update(Org).where(Org.id == team).values(demo=is_demo))
        await db.commit()
    code = await worker._admin_old_calls_check(SimpleNamespace(org=[team], teams=20, limit=200))
    result = json.loads(capsys.readouterr().out)
    assert (code, result["before_team"], result["missing"]) == ((0, 0, 0) if is_demo else (1, 1, 0))


def _naive_newest_ids(org: int, limit: int):
    return (select(CallRecord.id).where(CallRecord.org_id == org, CallRecord.created_at >= SINCE,
                                        CallRecord.created_at < LINE, CallRecord.kind != "async_poll")
            .order_by(CallRecord.id.desc()).limit(limit))


@pytest.mark.parametrize("limit", [1, 3, 6, 200])
async def test_the_check_lists_the_newest_ids_whatever_their_times(team, limit):
    """Ids and times do not agree: a row is written up to a while after its call ended."""
    await seed_teams(team + 1)
    await store(*(call(team, at) for at in (-9000, -30, -3000, -20, -10)), call(team, -1800), call(team, -5),
                call(team, -4, kind="async_poll"), call(team + 1, -3), call(team, 5), call(team, -40))
    async with session_maker() as db:
        expected = list((await db.execute(_naive_newest_ids(team, limit))).scalars())
    found = await old_calls_check._ours(Scope(team, SINCE, None, None), LINE, limit, by_time=False)
    assert [c.id for c in found] == expected and len(expected) == min(limit, 8)


@pytest.mark.skipif(infra_db._engine.dialect.name != "postgresql", reason="PostgreSQL query plans")
async def test_the_check_does_not_walk_the_newer_calls_of_every_team(team):
    await seed_teams(team + 1)
    rows = text("""INSERT INTO callrecord (org_id, user_email, tool_name, method, path, status_code, kind,
                       client, call_ref, budget_dim, budget_val, created_at, cached)
                   SELECT :org, '', 't', 'GET', '/', 200, 'call', '', '', '', '',
                          CAST(:newest AS timestamp) - n * interval '1 second', false
                   FROM generate_series(1, :count) AS n""")
    async with session_maker() as db:
        await db.execute(rows, {"org": team, "newest": LINE, "count": 3000})
        await db.execute(rows, {"org": team + 1, "newest": TODAY, "count": 30000})
        await db.commit()
        await db.execute(text("ANALYZE callrecord"))
        await db.commit()
    statements = []

    def record(conn, cursor, statement, parameters, context, executemany):
        if "callrecord" in statement:
            statements.append((statement, parameters))
    event.listen(infra_db._engine.sync_engine, "before_cursor_execute", record)
    try:
        assert len(await old_calls_check._ours(Scope(team, SINCE, None, None), LINE, 100, by_time=False)) == 100
    finally:
        event.remove(infra_db._engine.sync_engine, "before_cursor_execute", record)
    assert len(statements) == 2
    async with infra_db._engine.connect() as conn:
        for statement, parameters in statements:
            plan = (await conn.exec_driver_sql("EXPLAIN " + statement, parameters)).scalars().all()
            assert any("ix_callrecord_org_id_created_at" in line for line in plan), plan
            assert not any("callrecord_pkey" in line for line in plan), plan


async def test_not_configured_every_reader_reads_this_database_alone(clients, team, monkeypatch, archived):
    _off(monkeypatch)

    async def never(*_args, **_kwargs):
        raise AssertionError("asked ClickHouse")

    monkeypatch.setattr(clickhouse, "query", never)
    await store(*routed(team, "aa", -50 * 86400, [-50 * 86400 - 9, -50 * 86400 - 5]), grant(team, -60 * 86400))
    feed = (await clients.get("/activity")).json()
    assert len(feed["rows"]) == 4 and feed["next"] is None and "old_records" not in feed
    assert len((await clients.get("/calls")).json()) == 4
    assert len((await clients.get("/runs")).json()) == 1
    assert len((await clients.get("/calls/aa/result")).json()["children"]) == 2
    assert (await clients.get("/calls/aa")).json()["call"]["call_ref"] == "aa"
    for name in ("/calls/unknown", "/calls/unknown/result"):
        assert (await clients.get(name)).status_code == 404
    mark = {"call_id": "aa", "basis": "impression", "items": [{"index": 0, "verdict": "correct"}], "evidence_call_id": "x"}
    for path, body in (("/reviews", {"call_id": "aa", "usefulness": "useful"}), ("/marks", mark),
                       ("/feedback", {"category": "other", "message": "m", "call_ids": ["aa", "x"]})):
        assert (await clients.post(path, json=body)).status_code == 201


# --- the request on a call's row ----------------------------------------------------------------


ASKED = {"asked:r0": "q=someone", "empty:r0": "", "none:r0": None}


@pytest.fixture
async def with_text(database, ch, monkeypatch):
    """The table and the login have the column, and it holds what this database does."""
    monkeypatch.setattr(get_settings(), "old_calls_request_text", True)
    calls = [call(1, -60, call_ref=ref, archive_key_hash="k", request_text=asked) for ref, asked in ASKED.items()]
    await store(*calls)
    _admin("SYSTEM START MERGES callrecord", ch)   # stopped by `copy`, and an ALTER waits for them
    _admin("ALTER TABLE callrecord ADD COLUMN request_text Nullable(String)", ch)
    _admin(f"GRANT SELECT(request_text) ON {ch}.callrecord TO {ch}")
    async with session_maker() as db:
        rows = (await db.execute(select(CallRecord))).scalars().all()
        texts = dict((await db.execute(select(CallRecord.id, CallRecord.request_text))).all())
    COPIED.append("request_text")
    try:
        copies = [{**{c: getattr(r, c) for c in old_calls.COLUMNS}, "request_text": texts[r.id]} for r in rows]
        _insert(ch, copies, TODAY)
        yield copies
    finally:
        COPIED.remove("request_text")
        _admin(f"REVOKE SELECT(request_text) ON {ch}.callrecord FROM {ch}")
        _admin("ALTER TABLE callrecord DROP COLUMN request_text", ch)


@needs_clickhouse
async def test_only_a_read_that_asks_for_the_request_gets_it(with_text, monkeypatch):
    sent, query = [], clickhouse.query

    async def seen(sql, *args, **kwargs):
        sent.append(sql)
        return await query(sql, *args, **kwargs)

    monkeypatch.setattr(clickhouse, "query", seen)
    for made in with_text:
        ref = made["call_ref"]
        parent = call(1, -1, call_ref=ref.split(":")[0])
        since = LINE - timedelta(hours=2)
        found = [await old_calls.by_id(scope(), LINE, made["id"], request_text=True),
                 await old_calls.by_ref(scope(), LINE, ref, request_text=True),
                 *await old_calls.children(scope(), LINE, parent, since, request_text=True)]
        assert [c.request_text for c in found] == [ASKED[ref]] * 3
    assert sent and all("request_text" in sql for sql in sent)
    sent.clear()
    await old_calls.newest_by_time(scope(), LINE, limit=9)
    await old_calls.newest_by_id(scope(), LINE, limit=9)
    await old_calls.oldest_by_time(scope(), LINE, limit=9, since=SINCE)
    await old_calls.by_refs(scope(), LINE, [*ASKED])
    # Nor does a reader of single calls that has no use for it.
    await old_calls.by_id(scope(), LINE, made["id"])
    await old_calls.by_ref(scope(), LINE, ref)
    await old_calls.children(scope(), LINE, parent, since)
    assert len(sent) == 7 and not any("request_text" in sql for sql in sent)


@needs_clickhouse
async def test_an_erased_request_is_gone_before_clickhouse_knows(with_text):
    await store(CallRecordRemoval(org_id=1, call_ref="asked:r0", trimmed=False))
    found = await old_calls.by_ref(scope(), LINE, "asked:r0", request_text=True)
    assert (found.request_text, found.archive_key_hash) == (None, None)


@needs_clickhouse
async def test_the_check_compares_the_request_of_named_calls(with_text, ch):
    async with session_maker() as db:   # the check reads from when the team was made
        await db.execute(update(Org).values(created_at=SINCE))
        await db.commit()
    out = await old_calls_check.check(orgs=[1], teams=1, limit=9)
    assert (out["different_fields"], out["calls"]) == ({}, 9)   # two lists of three, and three one by one
    [empty] = [c for c in with_text if c["call_ref"] == "empty:r0"]
    _insert(ch, [{**empty, "request_text": None}], TODAY + timedelta(hours=1))
    out = await old_calls_check.check(orgs=[1], teams=1, limit=9)
    assert out["different_fields"] == {"request_text": 1} and "someone" not in str(out)


@needs_clickhouse
async def test_without_the_setting_the_column_is_not_asked_for(database, ch):
    """The table and the login of this test lack it."""
    made = call(1, -60, call_ref="asked:r0", request_text="q=someone")
    await store(made)
    await copy(ch)
    assert (await old_calls.by_ref(scope(), LINE, "asked:r0", request_text=True)).request_text is None


def test_the_request_setting_needs_a_clickhouse():
    with pytest.raises(ValidationError, match="old_calls_request_text needs old_calls_url"):
        Settings(old_calls_request_text=True)
