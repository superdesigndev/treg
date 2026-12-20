"""Enforce mode: a people tool's answer is checked against the opt-out list before the caller gets
it. Every person is made up."""
from __future__ import annotations

import asyncio
import gzip
import json
import multiprocessing
import time

from types import SimpleNamespace

import pytest
from sqlmodel import delete, select

from treg import archive, audit
from treg.application import review_answers
from treg.application.call import service as call_service
from treg.application.call import suppression, suppression_answer, suppression_paid, suppression_scan
from treg.application.call.types import SUPPRESSION_REFUSALS, CallFailure, UpstreamResponse
from treg.config import get_settings
from treg.domain import suppression as rules
from treg.infra.db import session_maker
from treg.models import Hold, LedgerEntry, PeopleSuppression

import suppression_scan_children
from test_archive import _own_key, _rows, serve  # noqa: F401
from test_marketplace_call import EP, _balance
from test_suppression_call import _block, _row, suppression_on  # noqa: F401
from test_suppression_rehearse import ANSWER, CALL, _listing, people_tool, platform_on  # noqa: F401

JANE = ("email", "jane@example.com")
ENDPOINT = {"id": "x.find", "people_data": True}
PEOPLE = {"people": [{"full_name": "Jane Example", "email": "jane@example.com"},
                     {"full_name": "Omar Example", "email": "omar@example.com"}]}
WITHOUT_JANE = {"people": [{"full_name": "Omar Example", "email": "omar@example.com"}]}
WITHOUT_JANE_BYTES = json.dumps(WITHOUT_JANE).encode()


async def _unblock() -> None:
    """Remove every entry, as staff remove a person who opted back in."""
    async with session_maker() as db:
        await db.execute(delete(PeopleSuppression).where(PeopleSuppression.kind != rules.KEYCHECK_KIND))
        await db.commit()
    await suppression._list.refresh()


@pytest.fixture
def listed(monkeypatch):
    """A trusted list that holds Jane."""
    monkeypatch.setattr(suppression, "trusted_list", lambda: _listing(JANE))


async def _check(answer, *, own_key: bool = False, content_type: str = "application/json",
                 encoding: str = "", endpoint: dict = ENDPOINT) -> suppression_answer.Checked:
    body = answer if isinstance(answer, bytes) else json.dumps(answer, indent=1).encode()
    return await suppression_answer.check_answer(endpoint, body, content_type=content_type,
                                                 content_encoding=encoding, own_key=own_key)


async def _refused(answer, **kw) -> CallFailure:
    with pytest.raises(CallFailure) as refused:
        await _check(answer, **kw)
    return refused.value


async def test_an_answer_naming_nobody_listed_is_the_same_bytes(listed):
    body = json.dumps({"people": [{"full_name": "Omar Example", "email": "omar@example.com"}]}).encode()
    checked = await _check(body)
    assert checked.body is body and checked.removed == 0


async def test_a_listed_person_in_a_list_of_people_loses_only_their_row(listed):
    checked = await _check(PEOPLE)
    assert checked.removed == 1 and not checked.shared
    assert checked.body == json.dumps(WITHOUT_JANE, indent=1).encode()


@pytest.mark.parametrize("answer", [
    {"full_name": "Jane Example", "email": "jane@example.com", "phone": "+1 415 555 2671"},
    {"people": [{"full_name": "Jane Example", "email": "jane@example.com"},
                {"full_name": "Omar Example", "email": "jane@example.com"}]},
    {"emails": [{"type": "work", "value": "jane@example.com"}, {"type": "home", "value": "j@example.org"}],
     "full_name": "Jane Example"},
    b"Jane Example <jane@example.com>, Omar Example <omar@example.com>",
], ids=["one_person", "every_row", "one_persons_entries", "not_json"])
async def test_an_answer_the_cut_cannot_clean_is_withheld_whole(listed, answer):
    refused = await _refused(answer)
    assert (refused.status_code, refused.kind) == (451, "opted_out_answer")
    assert refused.kind in SUPPRESSION_REFUSALS
    assert "jane" not in json.dumps(refused.detail).lower()


async def test_a_repeated_key_on_the_way_to_the_value_is_withheld(listed):
    body = (b'{"people": [{"full_name": "Jane Example", "email": "jane@example.com", "email": "x@example.com"},'
            b' {"full_name": "Omar Example", "email": "omar@example.com"}]}')
    with pytest.raises(CallFailure) as refused:
        await _check(body)
    assert refused.value.kind == "opted_out_answer"


async def test_two_listed_people_in_two_lists_both_go_and_are_counted_together(monkeypatch):
    monkeypatch.setattr(suppression, "trusted_list", lambda: _listing(JANE, ("email", "lin@example.com")))
    answer = {"people": PEOPLE["people"],
              "colleagues": [{"full_name": "Lin Example", "email": "lin@example.com"},
                             {"full_name": "Ana Example", "email": "ana@example.com"}]}
    checked = await _check(answer)
    assert checked.removed == 2
    assert b"jane@" not in checked.body and b"lin@" not in checked.body and b"ana@" in checked.body


async def test_a_compressed_answer_is_read_and_a_cut_one_goes_out_plain(listed):
    plain = json.dumps(PEOPLE, indent=1).encode()
    checked = await _check(gzip.compress(plain), encoding="gzip")
    assert checked.body == json.dumps(WITHOUT_JANE, indent=1).encode()
    untouched = gzip.compress(json.dumps(WITHOUT_JANE).encode())
    assert (await _check(untouched, encoding="gzip")).body is untouched


@pytest.mark.parametrize("body, encoding", [
    (b"\xff\xfe\x00not text", ""), (b"compressed another way", "br"), (b"\x1f\x8b broken gzip", "gzip"),
], ids=["not_text", "unknown_compression", "broken_gzip"])
async def test_an_answer_treg_cannot_read_is_withheld_502(listed, body, encoding):
    refused = await _refused(body, encoding=encoding)
    assert (refused.status_code, refused.kind) == (502, "suppression_answer_unreadable")
    assert refused.kind not in SUPPRESSION_REFUSALS


async def test_an_answer_over_the_bound_is_withheld_502(listed, monkeypatch):
    monkeypatch.setattr(suppression_answer, "_PLATFORM_BODY_MAX", 1024)
    refused = await _refused({"people": [{"full_name": "Omar Example", "notes": "x" * 2000}]})
    assert refused.kind == "suppression_answer_unreadable"


async def test_media_passes_unread(listed, monkeypatch):
    monkeypatch.setattr(suppression_scan, "judge", lambda *a: pytest.fail("media was read"))
    body = b"\x89PNG jane@example.com"
    assert (await _check(body, content_type="image/png")).body is body


async def test_the_texts_say_who_was_charged(listed):
    treg_key = (await _refused(PEOPLE["people"][0])).detail["message"]
    own_key = (await _refused(PEOPLE["people"][0], own_key=True)).detail["message"]
    assert "did not charge you." in treg_key and "Do not ask another provider" in treg_key
    assert "this call used your own key, so your provider may have" in own_key
    assert treg_key.split(". ")[0] == own_key.split(". ")[0]
    unreadable = (await _refused(b"\xff\xfe\x00", own_key=True)).detail["message"]
    assert "over 8 MiB" in unreadable and "your provider may have" in unreadable


async def test_a_value_in_more_than_a_few_rows_is_shared_and_sends_the_alarm(monkeypatch):
    monkeypatch.setattr(suppression, "trusted_list", lambda: _listing(("phone", "+14155552671")))
    seen = []
    monkeypatch.setattr(suppression_answer.analytics, "capture", lambda who, event, props: seen.append((event, props)))
    answer = {"people": [{"full_name": f"Person{n} Example", "email": f"p{n}@example.com",
                          "phone": "+1 415 555 2671" if n < 5 else f"+1 415 555 01{n:02d}"} for n in range(8)]}
    checked = await _check(answer)
    assert checked.removed == 5 and checked.shared
    assert ("optout_shared_value", {"endpoint_id": "x.find", "rows": 5}) in seen


async def test_an_untrusted_list_refuses_503(monkeypatch):
    monkeypatch.setattr(suppression, "trusted_list", lambda: None)
    refused = await _refused(PEOPLE)
    assert (refused.status_code, refused.kind) == (503, "suppression_unavailable")


async def test_nothing_about_the_person_reaches_an_event_or_a_log(listed, monkeypatch, caplog):
    seen = []
    monkeypatch.setattr(suppression_answer.analytics, "capture", lambda who, event, props: seen.append(props))
    await _check(PEOPLE)
    await _refused(PEOPLE["people"][0])
    assert seen == [{"endpoint_id": "x.find", "result": "would_cut", "own_key": False, "rows": 1},
                    {"endpoint_id": "x.find", "result": "would_withhold", "own_key": False, "reason": "no_row"}]
    assert "jane" not in caplog.text.lower() and "example" not in caplog.text.lower()


def _middle(n: int = 3000) -> dict:
    """An answer between the inline and the process bounds: scanned on the one scan thread."""
    people = [{"full_name": f"Person{i} Example", "email": f"p{i}@example.com"} for i in range(n)]
    return {"people": [*PEOPLE["people"], *people]}


async def test_a_middle_answer_is_scanned_on_the_scan_thread(listed, monkeypatch):
    body = json.dumps(_middle()).encode()
    assert suppression_answer.INLINE_MAX < len(body) <= suppression_answer.THREAD_MAX
    called = []
    real = suppression_answer.suppression_rehearse.in_thread
    monkeypatch.setattr(suppression_answer.suppression_rehearse, "in_thread", lambda fn: called.append(1) or real(fn))
    checked = await _check(body)
    assert called == [1] and checked.removed == 1 and b"jane@" not in checked.body


async def test_a_scan_over_the_time_limit_withholds_503(listed, monkeypatch):
    monkeypatch.setattr(get_settings(), "suppression_answer_timeout_s", 0.05)
    real = suppression_scan.judge
    monkeypatch.setattr(suppression_scan, "judge", lambda *a: time.sleep(0.5) or real(*a))
    refused = await _refused(_middle())
    assert (refused.status_code, refused.kind, refused.retry_after_s) == (503, "suppression_answer_timeout", 5)
    assert "did not charge you" in refused.detail["message"]


async def test_a_scan_that_fails_withholds_and_logs_no_text(listed, monkeypatch, caplog):
    def fails(*a):
        raise ValueError("jane@example.com")

    monkeypatch.setattr(suppression_scan, "judge", fails)
    refused = await _refused(PEOPLE)
    assert (refused.kind, refused.log_kind) == ("suppression_answer_timeout", "suppression_answer_error")
    assert "jane" not in caplog.text


def _scan_children() -> list:
    return [p for p in multiprocessing.active_children() if p.name == "treg-suppression-answer"]


@pytest.fixture
def in_process(monkeypatch):
    """Every answer goes to a scan process."""
    monkeypatch.setattr(suppression_answer, "INLINE_MAX", 0)
    monkeypatch.setattr(suppression_answer, "THREAD_MAX", 0)


async def test_a_large_answer_is_scanned_in_a_separate_process(listed, in_process, monkeypatch):
    monkeypatch.setattr(suppression_scan, "judge", lambda *a: pytest.fail("scanned in the server's process"))
    checked = await _check(PEOPLE)
    assert checked.removed == 1 and checked.body == json.dumps(WITHOUT_JANE, indent=1).encode()
    with pytest.raises(CallFailure) as refused:
        await _check(PEOPLE["people"][0])
    assert refused.value.kind == "opted_out_answer"
    assert _scan_children() == []


async def _until(condition) -> None:
    for _ in range(500):
        if condition():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("never happened")


async def test_a_scan_process_past_the_time_limit_is_stopped(listed, in_process, monkeypatch):
    monkeypatch.setattr(suppression_answer, "_child", suppression_scan_children.slow)
    monkeypatch.setattr(get_settings(), "suppression_answer_timeout_s", 1.0)
    scan = asyncio.create_task(_check(PEOPLE))
    await _until(lambda: _scan_children())
    with pytest.raises(CallFailure) as refused:
        await scan
    assert refused.value.kind == "suppression_answer_timeout"
    await _until(lambda: not _scan_children())


async def test_a_cancelled_call_stops_its_scan_process(listed, in_process, monkeypatch):
    monkeypatch.setattr(suppression_answer, "_child", suppression_scan_children.slow)
    scan = asyncio.create_task(_check(PEOPLE))
    await _until(lambda: _scan_children())
    scan.cancel()
    with pytest.raises(asyncio.CancelledError):
        await scan
    await _until(lambda: not _scan_children())


async def test_a_scan_process_that_fails_withholds(listed, in_process, monkeypatch):
    monkeypatch.setattr(suppression_answer, "_child", suppression_scan_children.dies)
    refused = await _refused(PEOPLE)
    assert (refused.kind, refused.log_kind) == ("suppression_answer_timeout", "suppression_answer_error")


# ---- fresh answers, archive hits, replays and saved results through /call/ ------------------------

ONE_PERSON = json.dumps({"full_name": "Jane Example", "email": "jane@example.com"}).encode()


@pytest.fixture
async def enforce(clients, people_tool, suppression_on, monkeypatch):
    """Enforce mode on the people tool `EP`, with the switch on, its key set and an empty list
    loaded; `_block` lists."""
    monkeypatch.setattr(get_settings(), "suppression_answer_mode", "enforce")
    suppression_paid.reset()
    await suppression.warm()
    yield
    suppression_paid.reset()


def _vendor(monkeypatch, body: bytes, *, calls: list | None = None, closed: list | None = None) -> None:
    async def relay(request, upstream_url, tool, secrets, client, drop_params=None, force_identity=False,
                    before_outbound=None):
        if before_outbound is not None:
            await before_outbound()
        if calls is not None:
            calls.append(1)

        async def chunks():
            yield body

        async def close():
            if closed is not None:
                closed.append(1)

        return UpstreamResponse(200, ((b"content-type", b"application/json"),), chunks(), close)

    monkeypatch.setattr(call_service, "relay", relay)


async def _ledger() -> list[str]:
    """The kinds of the money entries written, in sorted order."""
    async with session_maker() as db:
        return sorted(e.kind for e in (await db.execute(select(LedgerEntry))).scalars()
                      if e.kind in ("reserve", "settle", "release"))


async def _held() -> list:
    async with session_maker() as db:
        return (await db.execute(select(Hold))).scalars().all()


async def test_a_cut_answer_costs_the_normal_price_and_says_how_many_rows_went(clients, enforce, monkeypatch):
    await _block(*JANE)
    _vendor(monkeypatch, WITHOUT_JANE_BYTES)
    plain = await clients.get(f"/call/{EP}?aweme_id=1")
    _vendor(monkeypatch, ANSWER)
    before = await _balance(clients)
    r = await clients.get(CALL)
    assert r.status_code == 200, r.text
    assert r.content == json.dumps(WITHOUT_JANE, indent=1).encode()
    assert r.headers["X-Treg-Opted-Out-Rows"] == "1" and "X-Treg-Opted-Out-Rows" not in plain.headers
    assert r.headers["X-Treg-Cost-Micro"] == plain.headers["X-Treg-Cost-Micro"] != "0"
    assert before - await _balance(clients) == int(r.headers["X-Treg-Cost-Micro"])
    assert await _ledger() == ["reserve", "reserve", "settle", "settle"]


async def test_a_withheld_answer_is_free_and_releases_its_hold_once(clients, enforce, monkeypatch):
    await _block(*JANE)
    calls = []
    _vendor(monkeypatch, ONE_PERSON, calls=calls)
    before = await _balance(clients)
    r = await clients.get(CALL)
    assert r.status_code == 451, r.text
    assert r.json()["detail"]["error"] == "opted_out_answer" and calls == [1]
    assert await _balance(clients) == before
    assert await _ledger() == ["release", "reserve"] and await _held() == []


async def test_a_withheld_answer_leaves_no_trace_of_the_person(clients, enforce, monkeypatch, caplog):
    await _block(*JANE)
    emitted = []
    monkeypatch.setattr(call_service.call_event_app, "emit", lambda *a, **kw: emitted.append(kw))
    _vendor(monkeypatch, ONE_PERSON)
    r = await clients.get(CALL)
    row = await _row(r)
    assert (row.refused_by, row.error_response, row.params_hash, row.cost_charged_micro) == (
        "opted_out", "treg: opted_out_answer", None, 0)
    assert not row.error_request and "aweme_id" not in row.path
    assert emitted == []
    _vendor(monkeypatch, ANSWER)
    cut = await clients.get(f"/call/{EP}?aweme_id=9")
    assert cut.status_code == 200
    (event,) = emitted
    assert event["answer_body"] is None
    assert "jane" not in caplog.text.lower()


async def test_a_cut_answer_is_not_archived(clients, enforce, serve, monkeypatch):
    await _block(*JANE)
    _vendor(monkeypatch, WITHOUT_JANE_BYTES)
    await clients.get(f"/call/{EP}?aweme_id=1")
    _vendor(monkeypatch, ANSWER)
    r = await clients.get(CALL)
    assert r.headers["X-Treg-Opted-Out-Rows"] == "1"
    _, snaps = await _rows()
    assert [s.body for s in snaps] == [WITHOUT_JANE_BYTES]


async def test_the_scan_holds_no_database_connection(clients, enforce, serve, monkeypatch, connections_held_here):
    await _block(*JANE)
    held = []
    real = suppression_answer.check_answer

    async def check(*a, **kw):
        held.append(connections_held_here())
        return await real(*a, **kw)

    monkeypatch.setattr(suppression_answer, "check_answer", check)
    _vendor(monkeypatch, ANSWER)
    await clients.get(CALL)                     # fresh, on treg's key
    _vendor(monkeypatch, WITHOUT_JANE_BYTES)
    await clients.get(f"/call/{EP}?aweme_id=1")  # recorded
    await archive.drain()
    hit = await clients.get(f"/call/{EP}?aweme_id=1")
    assert hit.headers["X-Treg-Cache"] == "hit"
    await _own_key(clients)
    await clients.get(f"/call/{EP}?aweme_id=2")  # fresh, on the team's own key
    assert held == [0, 0, 0, 0]


async def test_a_cancelled_check_releases_the_hold_once(clients, enforce, monkeypatch):
    await _block(*JANE)

    async def cancelled(*a, **kw):
        raise asyncio.CancelledError

    monkeypatch.setattr(suppression_answer, "check_answer", cancelled)
    _vendor(monkeypatch, ANSWER)
    with pytest.raises(asyncio.CancelledError):
        await clients.get(CALL)
    assert await _ledger() == ["release", "reserve"] and await _held() == []


async def test_an_own_key_answer_is_read_whole_and_cut(clients, enforce, monkeypatch):
    await _block(*JANE)
    await _own_key(clients)
    _vendor(monkeypatch, gzip.compress(ANSWER))

    async def gzipped(*a, **kw):
        response = await relay(*a, **kw)
        return UpstreamResponse(200, ((b"content-encoding", b"gzip"),), response.body_stream, response.close)

    relay = call_service.relay
    monkeypatch.setattr(call_service, "relay", gzipped)
    r = await clients.get(CALL)
    assert r.status_code == 200 and "X-Treg-Cost-Micro" not in r.headers
    assert r.content == json.dumps(WITHOUT_JANE, indent=1).encode() and r.headers["X-Treg-Opted-Out-Rows"] == "1"
    assert "content-encoding" not in r.headers


async def test_an_own_key_answer_naming_only_a_listed_person_is_withheld(clients, enforce, monkeypatch):
    await _block(*JANE)
    await _own_key(clients)
    closed: list = []
    _vendor(monkeypatch, ONE_PERSON, closed=closed)
    r = await clients.get(CALL)
    assert r.status_code == 451
    assert "your provider may have" in r.json()["detail"]["message"]
    assert closed == [1]


async def test_an_own_key_answer_over_the_bound_is_withheld_502(clients, enforce, monkeypatch):
    await _block(*JANE)
    await _own_key(clients)
    monkeypatch.setattr(call_service, "_PLATFORM_BODY_MAX", 1024)
    _vendor(monkeypatch, json.dumps({"people": [], "notes": "x" * 4096}).encode())
    r = await clients.get(CALL)
    assert (r.status_code, r.json()["detail"]["error"]) == (502, "suppression_answer_unreadable")


async def test_an_own_key_answer_streams_with_the_mode_off(clients, people_tool, suppression_on, monkeypatch):
    await _block(*JANE)
    await _own_key(clients)
    read = []
    monkeypatch.setattr(suppression_answer, "check_answer", lambda *a, **kw: read.append(1))
    _vendor(monkeypatch, ANSWER)
    r = await clients.get(CALL)
    assert r.status_code == 200 and r.content == ANSWER and read == []


async def test_an_archive_hit_is_checked_when_served(clients, enforce, serve, monkeypatch):
    calls = []
    _vendor(monkeypatch, ANSWER, calls=calls)
    first = await clients.get(CALL)                 # recorded while nobody is listed
    assert first.content == ANSWER
    await archive.drain()
    await _block(*JANE)
    hit = await clients.get(CALL)
    assert hit.headers["X-Treg-Cache"] == "hit" and hit.headers["X-Treg-Opted-Out-Rows"] == "1"
    assert hit.content == json.dumps(WITHOUT_JANE, indent=1).encode() and calls == [1]
    await _unblock()
    again = await clients.get(CALL)
    assert again.headers["X-Treg-Cache"] == "hit" and again.content == ANSWER
    assert "X-Treg-Opted-Out-Rows" not in again.headers


async def test_a_withheld_archive_hit_never_reaches_the_provider(clients, enforce, serve, monkeypatch):
    calls = []
    _vendor(monkeypatch, ONE_PERSON, calls=calls)
    await clients.get(CALL)
    await archive.drain()
    await _block(*JANE)
    before = await _balance(clients)
    r = await clients.get(CALL)
    assert r.status_code == 451 and calls == [1]
    assert await _balance(clients) == before and await _held() == []


async def test_a_replay_is_checked_when_served(clients, enforce, monkeypatch):
    key = {"Idempotency-Key": "enforce-replay"}
    _vendor(monkeypatch, ANSWER)
    first = await clients.get(CALL, headers=key)
    assert first.content == ANSWER
    await _block(*JANE)
    before = await _balance(clients)
    replay = await clients.get(CALL, headers=key)
    assert replay.headers["X-Treg-Idempotent-Replay"] == "true"
    assert replay.content == json.dumps(WITHOUT_JANE, indent=1).encode()
    assert replay.headers["X-Treg-Opted-Out-Rows"] == "1" and await _balance(clients) == before


async def test_a_replay_of_a_cut_answer_says_how_many_rows_went(clients, enforce, monkeypatch):
    await _block(*JANE)
    key = {"Idempotency-Key": "enforce-cut-replay"}
    _vendor(monkeypatch, ANSWER)
    first = await clients.get(CALL, headers=key)
    replay = await clients.get(CALL, headers=key)
    assert replay.headers["X-Treg-Idempotent-Replay"] == "true"
    assert replay.content == first.content and replay.headers["X-Treg-Opted-Out-Rows"] == "1"


async def test_a_replay_naming_only_a_listed_person_is_refused(clients, enforce, monkeypatch):
    key = {"Idempotency-Key": "enforce-replay-one"}
    _vendor(monkeypatch, ONE_PERSON)
    assert (await clients.get(CALL, headers=key)).status_code == 200
    await _block(*JANE)
    assert (await clients.get(CALL, headers=key)).status_code == 451


async def test_a_saved_result_is_checked_when_read(clients, enforce, serve, monkeypatch):
    _vendor(monkeypatch, ANSWER)
    cut = await clients.get(CALL)
    _vendor(monkeypatch, ONE_PERSON)
    one = await clients.get(f"/call/{EP}?aweme_id=1")
    await archive.drain()
    await audit.drain()
    await _block(*JANE)
    saved = (await clients.get(f"/calls/{cut.headers['X-Treg-Call-Id']}/result")).json()
    assert saved["stored"] and saved["response"]["opted_out_rows"] == 1
    assert json.loads(saved["response"]["body_text"]) == WITHOUT_JANE
    withheld = (await clients.get(f"/calls/{one.headers['X-Treg-Call-Id']}/result")).json()
    assert (withheld["stored"], withheld["response"], withheld["request"]) == (False, None, None)
    assert withheld["note"].startswith("withheld: this answer names a person")


async def test_a_saved_request_naming_a_listed_person_is_withheld(clients, enforce, serve, monkeypatch):
    _vendor(monkeypatch, WITHOUT_JANE_BYTES)
    r = await clients.get(f"/call/{EP}?aweme_id=7&email=jane@example.com")
    await archive.drain()
    await audit.drain()
    await _block(*JANE)
    saved = (await clients.get(f"/calls/{r.headers['X-Treg-Call-Id']}/result")).json()
    assert saved["stored"] is False and saved["note"].startswith("withheld")


async def test_the_review_judge_never_reads_an_answer_naming_a_listed_person(clients, enforce, serve, monkeypatch):
    _vendor(monkeypatch, ANSWER)
    r = await clients.get(CALL)
    await archive.drain()
    await audit.drain()
    org_id = (await clients.get("/orgs")).json()[0]["org_id"]
    review = SimpleNamespace(id=1, org_id=org_id, call_id=r.headers["X-Treg-Call-Id"])
    assert (await review_answers.answer_of(review)).state == "read"
    await _block(*JANE)
    assert await review_answers.answer_of(review) == review_answers.ABSENT
