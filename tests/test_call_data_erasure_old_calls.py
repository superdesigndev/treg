"""An erasure reaches the calls that only ClickHouse still has (docs/context/architecture/archive.md,
"Erasing specific call data")."""
from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy import select, update

from conftest import seed_teams
from treg import archive_bodies
from treg.application import call_data_erasure, old_calls
from treg.infra import clickhouse
from treg.infra import db as infra_db
from treg.infra.db import session_maker
from treg.models import (ArchiveKey, ArchiveKeyOrg, ArchiveSnapshot, AsyncTaskRecord, CallRecord,
                         CallRecordRemoval, CallReview, Org)
from test_old_calls import (  # noqa: F401 - fixtures
    FAILURES, LINE, _insert, _off, archived, call, ch, clickhouse_login, copy, drop_old_calls, failing,
    needs_clickhouse, routed, server, store, team, the_same_on_both_sides,
)

HOUR = 3600


async def answers_on_file(org: int, *key_hashes: str) -> None:
    """An archive answer the team paid for under each key, its body in object storage."""
    for key_hash in key_hashes:
        key = ArchiveKey(key_hash=key_hash, endpoint_id="serp.0", provider="serp", policy="cache")
        await store(key, ArchiveKeyOrg(org_id=org, key_hash=key_hash))
        await store(ArchiveSnapshot(key_id=key.id, version=1, content_hash=f"body-{key_hash}", size_bytes=1,
                                    body_storage="r2"))


async def keys_left() -> list[str]:
    async with session_maker() as db:
        return list((await db.execute(select(ArchiveKey.key_hash).order_by(ArchiveKey.key_hash))).scalars())


async def removals() -> list[tuple[str | None, bool]]:
    async with session_maker() as db:
        return [tuple(row) for row in (await db.execute(select(
            CallRecordRemoval.call_ref, CallRecordRemoval.trimmed).order_by(CallRecordRemoval.id))).all()]


async def planned(org: int, *names: str) -> dict:
    """The dry run's output without the one field that says which side has a call."""
    plan = (await call_data_erasure.dry_run(org, list(names))).to_json()
    plan.pop("old_call_refs", None)
    return plan


@pytest.fixture
def bodies(monkeypatch) -> list[str]:
    """The bodies deleted from object storage."""
    deleted: list[str] = []

    class Store:
        async def delete(self, content_hash):
            deleted.append(content_hash)

    monkeypatch.setattr(archive_bodies, "uses_r2", lambda: True)
    monkeypatch.setattr(archive_bodies, "_store", Store())
    return deleted


@needs_clickhouse
@pytest.mark.parametrize("at, children", [
    (-5, [-20, -10]),                              # all old
    (5, [-20, -10]), (5, [-10, 1]),                # the run crossed the line
    (HOUR - 10, [-5, HOUR - 20]),                  # as long as a run is looked back for
    (-5, [-10, 60]),                               # a child's row written late
    (-60, [-70, -10]),
    (2 * HOUR, [2 * HOUR - 5, 2 * HOUR - 1]),      # all recent
])
@pytest.mark.parametrize("name", ["aa", "aa:r0", "aa:r1", "aa:r1:p1"])
async def test_the_plan_is_the_same_wherever_the_calls_are(clients, team, ch, monkeypatch, bodies, at, children, name):
    """From this database alone, while both have the old calls, and once only ClickHouse has them. The
    fingerprint too, so a dry run stays valid while the rows are dropped."""
    await store(*routed(team, "aa", at, children),
                call(team, children[1], call_ref="aa:r1:p1", endpoint_id="serp.1", archive_key_hash="k-poll"),
                call(team, at, call_ref="aab"), call(team, at, call_ref="b", archive_key_hash="k-b"))
    await answers_on_file(team, "k-aa:r0", "k-aa:r1", "k-poll", "k-b")
    plan = await the_same_on_both_sides(monkeypatch, ch, lambda: planned(team, name))
    family = {"aa": ["aa:r0", "aa:r1", "aa:r1:p1"], "aa:r1": ["aa:r1:p1"]}.get(name, [])
    assert (plan["errors"], plan["call_refs"], plan["child_call_refs"]) == ([], [name], family)
    assert plan["parent_call_refs"] == {"aa": [], "aa:r1:p1": ["aa", "aa:r1"]}.get(name, ["aa"])
    assert plan["parent_answer_refs"] == (["aa"] if name == "aa:r1" else [])
    assert plan["archive_objects"] == sorted(
        {"aa:r0": "body-k-aa:r0", "aa:r1": "body-k-aa:r1", "aa:r1:p1": "body-k-poll"}[ref]
        for ref in [name, *family] if ref != "aa")


@needs_clickhouse
async def test_an_old_call_is_named_by_its_number_too(clients, team, ch, monkeypatch):
    await seed_teams(team + 1)
    mine, run, theirs = (call(team, -60, call_ref="mine"), call(team, -60), call(team + 1, -60, call_ref="theirs"))
    await store(mine, run, theirs)
    await copy(ch)
    await drop_old_calls()
    assert (await planned(team, str(mine.id), "mine"))["call_refs"] == ["mine"]
    assert "has no call ref" in (await planned(team, str(run.id)))["errors"][0]
    # A read is bound to the team, so another team's old call cannot be told from none.
    assert (await planned(team, "theirs", str(theirs.id), "none"))["errors"] == [
        f"call {name}: not found" for name in ("theirs", theirs.id, "none")]


@needs_clickhouse
@pytest.mark.parametrize("dropped", [False, True])
async def test_an_old_call_is_erased_and_reads_as_erased_at_once(clients, team, ch, bodies, archived, dropped):
    """ClickHouse itself is not changed here: what a reader is given has to come out erased."""
    await store(*routed(team, "aa", 5, [-20, -10]), call(team, -30, call_ref="kept", archive_key_hash="k-kept"),
                CallReview(org_id=team, user_email="a@example.com", call_id="aa:r0", endpoint_id="serp.0",
                           usefulness="useful"))
    await answers_on_file(team, "k-aa:r0", "k-aa:r1", "k-kept")
    await copy(ch)
    if dropped:
        await drop_old_calls()
    assert (await clients.get("/calls/aa:r0/result")).json()["stored"] is True
    plan = await call_data_erasure.dry_run(team, ["aa"])
    assert plan.old_call_refs == ["aa:r0", "aa:r1"]
    result = await call_data_erasure.execute(team, ["aa"], plan.fingerprint)
    assert (result.errors, result.old_calls_listed, result.archive_keys_deleted) == ([], 2, 2)
    # The rows of this database: the parent, and its children while they are here.
    assert (result.calls_trimmed, result.reviews_deleted) == ((1 if dropped else 3), 1)
    assert await removals() == [("aa", True), ("aa:r0", True), ("aa:r1", True)]
    assert (sorted(bodies), await keys_left()) == (["body-k-aa:r0", "body-k-aa:r1"], ["k-kept"])
    for ref in ("aa", "aa:r0", "aa:r1"):
        body = (await clients.get(f"/calls/{ref}/result")).json()
        assert (body["stored"], body["path"]) == (False, "https://api.example.com")
    assert {c["call_ref"]: (c["path"], c["has_result"]) for c in (await clients.get("/calls")).json()} == {
        **{ref: ("https://api.example.com", False) for ref in ("aa", "aa:r0", "aa:r1")},
        "kept": ("https://api.example.com/search?q=1", True)}
    again = await call_data_erasure.dry_run(team, ["aa"])
    assert (again.errors, again.archive_key_ids, again.calls_with_error_evidence) == ([], [], 0)


@needs_clickhouse
async def test_an_answer_an_old_call_left_in_place_needs_stays(clients, team, ch, bodies):
    """The siblings of a named call keep what they also point at, old or not."""
    await store(call(team, -20, call_ref="aa:s0", archive_key_hash="shared"),
                call(team, 1, call_ref="aa:s1", archive_key_hash="shared"),
                call(team, 5, call_ref="aa", credential_tier="hub"))
    await answers_on_file(team, "shared")
    await copy(ch)
    await drop_old_calls()
    plan = await call_data_erasure.dry_run(team, ["aa:s1"])
    assert (plan.other_calls_on_archive_keys, plan.archive_key_ids) == (["aa:s0"], [])
    await call_data_erasure.execute(team, ["aa:s1"], plan.fingerprint)
    assert (bodies, await keys_left(), await removals()) == ([], ["shared"], [("aa:s1", True)])


@needs_clickhouse
async def test_an_old_parent_that_served_the_answer_loses_its_copy(clients, team, ch, bodies):
    """It is listed without `trimmed`: its own request is another question."""
    await store(*routed(team, "aa", -5, [-20, -10]))
    async with session_maker() as db:
        await db.execute(update(CallRecord).where(CallRecord.call_ref == "aa").values(archive_key_hash="k-parent"))
        await db.commit()
    await answers_on_file(team, "k-parent", "k-aa:r0", "k-aa:r1")
    await copy(ch)
    await drop_old_calls()
    plan = await call_data_erasure.dry_run(team, ["aa:r1"])
    result = await call_data_erasure.execute(team, ["aa:r1"], plan.fingerprint)
    assert (result.old_calls_listed, await keys_left()) == (2, ["k-aa:r0"])
    assert await removals() == [("aa", False), ("aa:r1", True)]


@needs_clickhouse
async def test_an_old_async_calls_terminal_answer_and_request_go(clients, team, ch):
    from treg import archive
    terminal = archive.cache_key("GET", "video.make", "treg://asynctasks/task", b"", {})
    await store(call(team, -60, call_ref="task", endpoint_id="video.make", archive_key_hash="k"))
    await answers_on_file(team, "k", terminal)
    await store(AsyncTaskRecord(call_id="task", org_id=team, provider="video", endpoint_id="video.make",
                                reserved_micro=5, next_check_at=LINE, status="settled", settled_micro=4,
                                settlement_basis={"terms": {"method": "POST", "request": {"prompt": "someone"}}}))
    await copy(ch)
    await drop_old_calls()
    plan = await call_data_erasure.dry_run(team, ["task"])
    result = await call_data_erasure.execute(team, ["task"], plan.fingerprint)
    assert (result.archive_keys_deleted, result.async_requests_erased, await keys_left()) == (2, 1, [])


@needs_clickhouse
@pytest.mark.parametrize("change", ["a child arrives", "erased by another run"])
async def test_a_change_among_old_calls_needs_a_new_dry_run(clients, team, ch, bodies, change):
    await store(call(team, -60, call_ref="aa", archive_key_hash="k"))
    await answers_on_file(team, "k")
    await copy(ch)
    await drop_old_calls()
    plan = await call_data_erasure.dry_run(team, ["aa"])
    if change == "a child arrives":
        child = call(team, -61, id=10**6, call_ref="aa:r0")
        _insert(ch, [{c: getattr(child, c) for c in old_calls.COLUMNS}], LINE)
        before = []
    else:
        await store(CallRecordRemoval(org_id=team, call_ref="aa", trimmed=True))
        before = [("aa", True)]
    result = await call_data_erasure.execute(team, ["aa"], plan.fingerprint)
    assert "fingerprint mismatch" in result.errors[0]
    assert (bodies, await keys_left(), await removals()) == ([], ["k"], before)


async def test_nothing_is_erased_while_clickhouse_fails(clients, team, failing, monkeypatch, bodies):
    """However it fails, and also for calls that are here: one of theirs may be there."""
    await store(call(team, 5, call_ref="aa", archive_key_hash="k"))
    await answers_on_file(team, "k")
    url = old_calls.get_settings().old_calls_url
    _off(monkeypatch)
    fingerprint = (await call_data_erasure.dry_run(team, ["aa"])).fingerprint
    monkeypatch.setattr(old_calls.get_settings(), "old_calls_url", url)
    plan = await call_data_erasure.dry_run(team, ["aa"])
    assert (plan.errors, plan.fingerprint) == ([call_data_erasure.OLD_CALLS_UNREADABLE], "")
    result = await call_data_erasure.execute(team, ["aa"], fingerprint)
    assert result.errors == [call_data_erasure.OLD_CALLS_UNREADABLE]
    assert (bodies, await keys_left(), await removals()) == ([], ["k"], [])
    async with session_maker() as db:
        assert (await db.execute(select(CallRecord.archive_key_hash))).scalars().all() == ["k"]


async def test_calls_that_cannot_be_old_need_no_clickhouse(clients, team, monkeypatch):
    await store(*routed(team, "aa", 2 * HOUR, [2 * HOUR - 9, 2 * HOUR - 5]), call(team, -60, call_ref="old"))
    async with server(monkeypatch, FAILURES["error"]) as asked:
        plan = await call_data_erasure.dry_run(team, ["aa:r0"])
        assert (plan.errors, plan.parent_call_refs, asked) == ([], ["aa"], [])
        assert (await call_data_erasure.dry_run(team, ["old"])).errors and asked
        # A team made after the line has no old call at all.
        asked.clear()
        async with session_maker() as db:
            await db.execute(update(Org).where(Org.id == team).values(created_at=LINE + timedelta(hours=1)))
            await db.commit()
        assert (await call_data_erasure.dry_run(team, ["none"])).errors == ["call none: not found"] and not asked


@pytest.mark.skipif(infra_db._is_sqlite, reason="SQLite shares one connection")
async def test_an_erasure_holds_no_connection_while_clickhouse_answers(clients, team, monkeypatch):
    await store(call(team, 5, call_ref="aa:r0"), call(team, 6, call_ref="aa"))
    held = []

    async def look(*_args, **_kwargs):
        held.append(sum(e.pool.checkedout() for e in (infra_db._engine, infra_db._admin_engine)))
        return []

    async with server(monkeypatch, b""):
        monkeypatch.setattr(clickhouse, "query", look)
        await call_data_erasure.dry_run(team, ["aa:r0", "12345"])
    assert held and set(held) == {0}


async def test_without_clickhouse_the_output_is_what_it_was(clients, team, monkeypatch):
    async def never(*_args, **_kwargs):
        raise AssertionError("asked ClickHouse")

    monkeypatch.setattr(clickhouse, "query", never)
    await store(*routed(team, "aa", -50 * 86400, [-50 * 86400 - 9]))
    plan = await call_data_erasure.dry_run(team, ["aa"])
    result = await call_data_erasure.execute(team, ["aa"], plan.fingerprint)
    assert (plan.child_call_refs, result.errors, result.calls_trimmed) == (["aa:r0"], [], 2)
    assert not {"old_call_refs", "old_calls_listed"} & (plan.to_json().keys() | result.to_json().keys())
