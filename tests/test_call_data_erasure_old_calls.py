"""An erasure reaches the calls that only ClickHouse still has (docs/context/architecture/archive.md,
"Erasing specific call data")."""
from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import select, text, update

from conftest import seed_teams
from treg import archive, archive_bodies
from treg.application import call_data_erasure, call_objects, evidence_retention, old_calls
from treg.call_frames import pack
from treg.config import get_settings
from treg.infra import clickhouse
from treg.infra import db as infra_db
from treg.infra.db import session_maker
from treg.infra.object_store import call_name
from treg.models import (ArchiveKey, ArchiveKeyOrg, ArchiveSnapshot, AsyncTaskRecord, CallRecord,
                         CallRecordRemoval, CallReview, Org)
from test_old_calls import (  # noqa: F401 - fixtures
    FAILURES, LINE, _insert, _off, archived, call, ch, clickhouse_login, copy, drop_old_calls, failing,
    needs_clickhouse, routed, server, store, team, text_column, the_same_on_both_sides,
)
from test_call_objects import bucket, frame, no_bucket  # noqa: F401 - fixtures

HOUR = 3600
DAYS = call_data_erasure.FIND_MAX_DAYS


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
@pytest.mark.parametrize("at", [-1000, -60, 5])
@pytest.mark.parametrize("child", ["aa:fallback", "aa:p7"])
async def test_a_child_sent_after_its_parent_was_recorded_is_erased_too(clients, team, ch, monkeypatch, at, child):
    """It waited for a slow provider. On either side of the line, and with the line between the two."""
    await store(call(team, at, call_ref="aa"), call(team, at + 250, call_ref=child, archive_key_hash="k"),
                call(team, at + 250, call_ref="ab:fallback"))
    await answers_on_file(team, "k")
    plan = await the_same_on_both_sides(monkeypatch, ch, lambda: planned(team, "aa"))
    assert (plan["errors"], plan["child_call_refs"], len(plan["archive_key_ids"])) == ([], [child], 1)


def submission(org: int, ref: str, at: float) -> AsyncTaskRecord:
    return AsyncTaskRecord(call_id=ref, org_id=org, provider="video", endpoint_id="video.make", reserved_micro=5,
                           created_at=LINE + timedelta(seconds=at), next_check_at=LINE, status="settled",
                           settled_micro=4,
                           settlement_basis={"terms": {"method": "POST", "request": {"prompt": "someone"}}})


@needs_clickhouse
@pytest.mark.parametrize("at", [-1000, -20, 5])
@pytest.mark.parametrize("name", ["aa", "aa:r0"])
async def test_a_submission_whose_row_was_shed_is_erased_with_its_polls(clients, team, ch, monkeypatch, at, name):
    """Only its task is left between the call and the poll."""
    terminal = archive.cache_key("GET", "video.make", "treg://asynctasks/aa:r0", b"", {})
    await store(call(team, at + 60, call_ref="aa"), call(team, at + 30, call_ref="aa:r0:p1", archive_key_hash="k"),
                submission(team, "aa:r0", at), submission(team, "ab:r0", at))
    await answers_on_file(team, "k", terminal)
    plan = await the_same_on_both_sides(monkeypatch, ch, lambda: planned(team, name))
    assert (plan["errors"], sorted({*plan["call_refs"], *plan["child_call_refs"]} - {"aa"})) == (
        [], ["aa:r0", "aa:r0:p1"])
    assert (plan["async_requests"], len(plan["archive_key_ids"])) == (1, 2)
    await call_data_erasure.execute(team, [name], plan["fingerprint"])
    assert ("aa:r0", True) in await removals() and ("aa:r0:p1", True) in await removals()
    assert await keys_left() == []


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
@pytest.mark.parametrize("at", [-1000, -10, 5, 3 * HOUR])
@pytest.mark.parametrize("name, sibling", [("aa:s1", "aa:s0"), ("aa:s0", "aa:s1"), ("aa:s1:r0", "aa:s0"),
                                           ("aa:s1:r0", "aa:s1:r1")])
async def test_an_answer_a_sibling_needs_stays_though_the_parents_row_was_shed(
        clients, team, ch, monkeypatch, bodies, at, name, sibling):
    await store(call(team, at + 20 * (name > sibling), call_ref=name, archive_key_hash="shared"),
                call(team, at + 20 * (name < sibling), call_ref=sibling, archive_key_hash="shared"))
    await answers_on_file(team, "shared")
    plan = await the_same_on_both_sides(monkeypatch, ch, lambda: planned(team, name))
    assert (plan["errors"], plan["call_refs"], plan["child_call_refs"]) == ([], [name], [])
    assert (plan["other_calls_on_archive_keys"], plan["archive_key_ids"]) == ([sibling], [])
    await call_data_erasure.execute(team, [name], plan["fingerprint"])
    assert (bodies, await keys_left(), await removals()) == ([], ["shared"], [(name, True)])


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


async def test_nothing_is_erased_while_clickhouse_fails(clients, team, failing, monkeypatch, bodies, quick):
    """However it fails, and also for calls that are here: one of theirs may be there."""
    await store(call(team, 5, call_ref="aa", archive_key_hash="k"))
    await answers_on_file(team, "k")
    url = old_calls.get_settings().old_calls_url
    _off(monkeypatch)
    fingerprint = (await call_data_erasure.dry_run(team, ["aa"])).fingerprint
    monkeypatch.setattr(old_calls.get_settings(), "old_calls_url", url)
    plan = await call_data_erasure.dry_run(team, ["aa"])
    assert (plan.errors, plan.fingerprint) == ([call_data_erasure.OLD_CALLS_UNREADABLE], "")
    assert quick == [old_calls.RETRY_AFTER_S] * 2 and len(failing) == 3
    result = await call_data_erasure.execute(team, ["aa"], fingerprint)
    assert result.errors == [call_data_erasure.OLD_CALLS_UNREADABLE]
    assert (bodies, await keys_left(), await removals()) == ([], ["k"], [])
    async with session_maker() as db:
        assert (await db.execute(select(CallRecord.archive_key_hash))).scalars().all() == ["k"]


@needs_clickhouse
@pytest.mark.parametrize("busy, waits", [(1, 1), (2, 2), (3, 2)])
@pytest.mark.parametrize("read", range(6))
async def test_a_plan_waits_out_a_busy_moment(clients, team, ch, monkeypatch, quick, read, busy, waits):
    """Whichever of its reads meets it: the read is asked again, up to twice, and no other one is."""
    await store(*routed(team, "aa", -5, [-20, -10]), named := call(team, -60, call_ref="b"))
    await copy(ch)
    await drop_old_calls()
    names, asked, real = [str(named.id), "aa:r0"], [], clickhouse.query
    whole = await call_data_erasure.dry_run(team, names)

    async def query(*args, **kwargs):
        asked.append(args)
        if read < len(asked) <= read + busy:
            raise clickhouse.ClickHouseUnavailable
        return await real(*args, **kwargs)

    monkeypatch.setattr(clickhouse, "query", query)
    plan = await call_data_erasure.dry_run(team, names)
    if busy > 2:
        assert (plan.errors, plan.fingerprint, len(asked)) == ([call_data_erasure.OLD_CALLS_UNREADABLE], "", read + 3)
    else:
        assert (plan, len(asked)) == (whole, 6 + busy)
    assert quick == [old_calls.RETRY_AFTER_S] * waits


async def test_calls_that_cannot_be_old_need_no_clickhouse(clients, team, monkeypatch, quick):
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


@pytest.fixture
async def legacy(clients, team):
    """The calls 1 to 3 of a team, and the table that `callrecord` replaced with a copy of each."""
    if infra_db._is_sqlite:
        pytest.skip("callrecord is replaced on PostgreSQL only")
    await store(*(call(team, i, id=i, call_ref=f"c{i}", path=SOMEONE, archive_key_hash=f"k{i}") for i in (1, 2, 3)))
    await _sql("CREATE TABLE callrecord_legacy (LIKE callrecord)",
               "INSERT INTO callrecord_legacy SELECT * FROM callrecord")
    yield team
    await _sql("DROP TABLE callrecord_legacy")


async def _sql(*statements: str) -> None:
    async with session_maker() as db:
        for statement in statements:
            await db.execute(text(statement))
        await db.commit()


@pytest.mark.parametrize("gone", ["id = 1", "true"])
async def test_calls_left_in_the_replaced_table_are_not_passed_over(legacy, bodies, gone):
    """The named call is here, and one of its children could be there."""
    await answers_on_file(legacy, "k3")
    fingerprint = (await call_data_erasure.dry_run(legacy, ["c3"])).fingerprint
    assert fingerprint
    await _sql(f"DELETE FROM callrecord WHERE {gone}")
    refused = [call_data_erasure.OLD_CALLS_NOT_SEARCHED]
    plan = await call_data_erasure.dry_run(legacy, ["c3"])
    assert (plan.errors, plan.fingerprint) == (refused, "")
    assert (await call_data_erasure.execute(legacy, ["c3"], fingerprint)).errors == refused
    assert (bodies, await keys_left(), await removals()) == ([], ["k3"], [])
    assert await call_data_erasure.find_calls(legacy, ["someone@example.com"], days=DAYS) == {
        "org_id": legacy, "days": DAYS, "error": refused[0]}


@pytest.mark.parametrize("change", [
    "SELECT 1",                                       # every row was copied
    "DELETE FROM callrecord_legacy WHERE id = 1",     # `callrecord` reaches further back
    "DELETE FROM callrecord_legacy",
])
async def test_a_replaced_table_whose_calls_are_all_here_is_no_obstacle(legacy, change):
    await _sql(change)
    found = await call_data_erasure.find_calls(legacy, ["someone@example.com"], days=DAYS)
    assert found["call_refs"] == ["c1", "c2", "c3"]
    plan = await call_data_erasure.dry_run(legacy, ["c3"])
    result = await call_data_erasure.execute(legacy, ["c3"], plan.fingerprint)
    assert (result.errors, result.calls_trimmed, await removals()) == ([], 1, [("c3", True)])


@needs_clickhouse
async def test_with_clickhouse_the_replaced_table_is_no_obstacle(legacy, ch):
    await _sql("DELETE FROM callrecord WHERE id = 1")
    assert (await call_data_erasure.dry_run(legacy, ["c3"])).errors == []
    assert "error" not in await call_data_erasure.find_calls(legacy, ["someone@example.com"], days=DAYS)


@needs_clickhouse
@pytest.mark.parametrize("page", [1, 2, 2000])
async def test_error_evidence_that_only_the_replaced_table_has_is_found_and_erased(clients, team, ch, monkeypatch, page):
    """ClickHouse has the calls without it, and those before the line are no longer in `callrecord`. The
    first of them has the highest id."""
    if infra_db._is_sqlite:
        pytest.skip("callrecord is replaced on PostgreSQL only")
    monkeypatch.setattr(call_data_erasure, "_FIND_PAGE", page)
    monkeypatch.setattr(call_data_erasure, "_FIND_PAUSE_S", 0)
    await seed_teams(team + 1)
    asked = "POST /x someone@example.com"
    await store(call(team, -95, id=10**6, call_ref="first"), call(team, -90, call_ref="old", error_request=asked),
                call(team, -85, call_ref="expired", error_request=evidence_retention.ERROR_EVIDENCE_EXPIRED,
                     error_response=evidence_retention.ERROR_EVIDENCE_EXPIRED), call(team, -80, call_ref="plain"),
                call(team, 5, call_ref="new", error_response=asked), call(team, 6, error_request=asked),
                call(team + 1, -70, call_ref="theirs", error_request=asked),
                call(team, -500 * 86400, call_ref="before", error_request=asked))
    await copy(ch)
    await _sql("CREATE TABLE callrecord_legacy (LIKE callrecord)",
               "INSERT INTO callrecord_legacy SELECT * FROM callrecord")
    try:
        async def look() -> tuple:
            found = await call_data_erasure.find_calls(team, ["someone@example.com"], days=DAYS)
            plan = await call_data_erasure.dry_run(team, ["old", "new", "plain", "expired"])
            return found["matched_in"], found["calls_matched"], plan.calls_with_error_evidence, plan.fingerprint

        both = await look()
        assert both[:3] == ({"old": ["error_evidence"], "new": ["error_evidence"]}, 2, 2)
        await drop_old_calls()
        assert await look() == both
        await call_data_erasure.execute(team, ["old", "new", "plain", "expired"], both[3])
        assert (await look())[:3] == ({}, 0, 0)
    finally:
        await _sql("DROP TABLE callrecord_legacy")


@pytest.mark.parametrize("parts, held", [
    (("<expired>", "<expired>"), 0), (("<expired>", None), 0), (("<erased>", None), 0), ((None, None), 0),
    (("<expired>", "kept"), 1), (("kept", None), 1)])
async def test_only_evidence_that_still_has_content_is_counted(clients, team, parts, held):
    await store(call(team, 5, call_ref="aa", error_request=parts[0], error_response=parts[1]))
    assert (await call_data_erasure.dry_run(team, ["aa"])).calls_with_error_evidence == held


# --- finding the calls ------------------------------------------------------------------------


@pytest.fixture
def quick(monkeypatch) -> list[float]:
    """The pauses, recorded and not slept."""
    slept: list[float] = []

    async def sleep(seconds):
        slept.append(seconds)

    monkeypatch.setattr(call_data_erasure, "asyncio", SimpleNamespace(sleep=sleep))
    return slept


SOMEONE = "https://api.example.com/people/someone%40example.com"


@needs_clickhouse
@pytest.mark.parametrize("page", [1, 2, 10_000])
async def test_the_search_finds_the_same_calls_wherever_they_are(clients, team, ch, monkeypatch, page):
    monkeypatch.setattr(call_data_erasure, "_FIND_OLD_PAGE", page)
    monkeypatch.setattr(call_data_erasure, "_FIND_PAUSE_S", 0)
    await seed_teams(team + 1)
    await store(ArchiveKey(key_hash="k", endpoint_id="serp.0", provider="serp", policy="cache",
                           req_url="https://api.example.com", req_body=b'{"email": "Someone@example.com"}'))
    await store(call(team, -50, call_ref="path", path=SOMEONE), call(team, -40, call_ref="body", archive_key_hash="k"),
                call(team, -40, call_ref="neither", archive_key_hash="unknown"), call(team, -30, path=SOMEONE),
                call(team, -20, call_ref="poll", kind="async_poll", path=SOMEONE),
                call(team, 20, call_ref="recent", path=SOMEONE), call(team + 1, -20, call_ref="theirs", path=SOMEONE))

    async def search() -> dict:
        found = await call_data_erasure.find_calls(team, ["someone@example.com"], days=DAYS)
        return {k: found.get(k) for k in ("call_refs", "matched_in", "error")}

    found = await the_same_on_both_sides(monkeypatch, ch, search)
    assert found == {"error": None, "call_refs": ["body", "path", "poll", "recent"], "matched_in": {
        "body": ["archive_request"], **{ref: ["request_url"] for ref in ("path", "poll", "recent")}}}
    scanned = await call_data_erasure.find_calls(team, ["someone@example.com"], days=DAYS)
    assert (scanned["calls_scanned"], scanned["old_calls_scanned"]) == (1, 5)


@pytest.mark.parametrize("page", [1, 2, 3, 2000])
async def test_the_search_reads_every_call_whatever_the_order_of_the_ids(clients, team, monkeypatch, page):
    """Ids do not rise with the time of the call, and calls can share one moment."""
    monkeypatch.setattr(call_data_erasure, "_FIND_PAGE", page)
    monkeypatch.setattr(call_data_erasure, "_FIND_PAUSE_S", 0)
    made = {"a": (102, 0), "b": (101, 0.001), "c": (103, 5), "d": (104, 5), "e": (100, 5), "f": (7, 2 * HOUR)}
    await store(*(call(team, at, id=n, call_ref=ref, path=SOMEONE) for ref, (n, at) in made.items()))
    found = await call_data_erasure.find_calls(team, ["someone@example.com"], days=DAYS)
    assert (found["call_refs"], found["calls_scanned"]) == (list(made), len(made))


@needs_clickhouse
async def test_the_search_leaves_out_what_is_erased_or_before_its_window(clients, team, ch, monkeypatch):
    """The erased one still has its path in ClickHouse."""
    monkeypatch.setattr(call_data_erasure, "utcnow_naive", lambda: LINE + timedelta(days=1))
    await store(*(call(team, at, call_ref=ref, path=SOMEONE) for at, ref in (
        (-60, "gone"), (-50, "kept"), (-3 * 86400, "before"))))
    await copy(ch)
    await drop_old_calls()
    plan = await call_data_erasure.dry_run(team, ["gone"])
    await call_data_erasure.execute(team, ["gone"], plan.fingerprint)
    found = await call_data_erasure.find_calls(team, ["someone@example.com"], days=2)
    assert (found["call_refs"], found["old_calls_scanned"]) == (["kept"], 2)


async def test_a_search_that_cannot_read_clickhouse_lists_nothing(clients, team, failing, quick):
    await store(call(team, 60, call_ref="recent", path=SOMEONE))
    found = await call_data_erasure.find_calls(team, ["someone@example.com"], days=DAYS)
    assert found == {"org_id": team, "days": DAYS, "error": call_data_erasure.OLD_CALLS_UNREADABLE}
    assert quick == [old_calls.RETRY_AFTER_S] * 2 and len(failing) == 3


async def test_a_search_waits_out_a_busy_moment_and_yields_to_customers(clients, team, monkeypatch, quick):
    """A page is asked again from where the search was, never two at once, and after each comes a pause
    as long as its query took."""
    monkeypatch.setattr(call_data_erasure, "_FIND_OLD_PAGE", 1)
    clock, asked = [0.0], []
    monkeypatch.setattr(call_data_erasure, "time", SimpleNamespace(monotonic=lambda: clock[0]))

    async def answer(sql, params, **_limits):
        asked.append(params.get("after_id"))
        clock[0] += 3
        if len(asked) in (2, 3, 5):
            raise clickhouse.ClickHouseUnavailable
        n = params.get("after_id", 0) + 1
        return [[n, team, str(LINE - timedelta(minutes=10 - n)), SOMEONE, f"c{n}", None]] if n < 4 else []

    async with server(monkeypatch, b""):
        monkeypatch.setattr(clickhouse, "query", answer)
        found = await call_data_erasure.find_calls(team, ["someone@example.com"], days=DAYS)
    assert (found["call_refs"], asked) == (["c1", "c2", "c3"], [None, 1, 1, 1, 2, 2, 3])
    assert quick == [3, 5, 5, 3, 5, 3]


async def test_a_search_without_clickhouse_is_what_it_was(clients, team):
    await store(call(team, -50 * 86400, call_ref="path", path=SOMEONE))
    found = await call_data_erasure.find_calls(team, ["someone@example.com"], days=DAYS)
    assert found == {"org_id": team, "days": DAYS, "calls_scanned": 1, "calls_matched": 1, "call_refs": ["path"],
                     "matched_in": {"path": ["request_url"]}}


# --- calls kept as one object ---------------------------------------------------------------------


def kept_as_object(org: int, at: float, ref: str, asked: str | None, **extra) -> CallRecord:
    """The hash is that of the question another call left in the archive's tables."""
    return call(org, at, **{"call_ref": ref, "request_text": asked, "endpoint_id": "apollo.people.search",
                            "archive_key_hash": "k", "archive_content_hash": archive.content_hash(b"{}"), **extra})


CUT = "q=1&" + call_objects.CUT


@needs_clickhouse
@pytest.mark.parametrize("page", [1, 2000])
async def test_the_search_reads_the_requests_of_calls_kept_as_objects(
        clients, team, ch, text_column, bucket, monkeypatch, page):
    monkeypatch.setattr(call_data_erasure, "_FIND_PAGE", page)
    monkeypatch.setattr(call_data_erasure, "_FIND_PAUSE_S", 0)
    refs = {name: f"{n:032x}" for n, name in enumerate(("text", "escaped", "cut", "cut, another", "cut, gone", "none"), 1)}
    asked = dict.fromkeys(refs, CUT) | {"text": "q=Someone%40example.com", "none": "",
                                        "escaped": '{"q": "\\u0073omeone@example.com"}'}
    for name, body in (("cut", b'{"q": "someone@example.com"}'), ("cut, another", b'{"q": "x"}')):
        bucket.objects[call_name(team, refs[name])] = pack(frame(team, refs[name], request=body, answer=b"{}"))
    await store(*(kept_as_object(team, -60 + n, ref, asked[name]) for n, (name, ref) in enumerate(refs.items())))

    async def search() -> dict:
        found = await call_data_erasure.find_calls(team, ["someone@example.com"], days=DAYS)
        return {k: found.get(k) for k in ("matched_in", "searched_in_part", "error")}

    found = await the_same_on_both_sides(monkeypatch, ch, search)
    assert found == {"matched_in": {refs[n]: ["archive_request"] for n in ("text", "escaped", "cut")},
                     "searched_in_part": [refs["cut, gone"]], "error": None}
    monkeypatch.setattr(get_settings(), "old_calls_request_text", False)
    blind = await call_data_erasure.find_calls(team, ["someone@example.com"], days=DAYS)
    assert (blind["call_refs"], blind["old_request_texts_searched"]) == ([], False)


async def test_a_search_that_cannot_read_storage_lists_nothing(clients, team, monkeypatch):
    """No bucket is configured."""
    await store(kept_as_object(team, 60, "a" * 32, CUT), call(team, 60, call_ref="b", path=SOMEONE))
    found = await call_data_erasure.find_calls(team, ["someone@example.com"], days=DAYS)
    assert found == {"org_id": team, "days": DAYS, "error": call_data_erasure.OBJECTS_UNREADABLE}
