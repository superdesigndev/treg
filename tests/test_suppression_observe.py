"""Observe mode: every people answer treg holds whole is checked against the real list in the
background, what enforce would do is counted, and nothing else changes. Every person is made up."""
from __future__ import annotations

import asyncio
import json
import threading
import time

import pytest
from httpx import AsyncClient

from treg import analytics
from treg.application.call import service as call_service
from treg.application.call import suppression, suppression_observe as observation
from treg.application.call import suppression_rehearse as rehearsal
from treg.application.call.types import UpstreamResponse
from treg.config import get_settings
from treg.domain.suppression import answers

from test_archive import _own_key, _rows, serve  # noqa: F401
from test_marketplace_call import EP, _balance, _fake_relay, platform_on  # noqa: F401
from test_suppression_rehearse import ANSWER, CALL, PEOPLE, _answered, _listing, _response, events, people_tool  # noqa: F401

JANE = ("email", "jane@example.com")


@pytest.fixture
def observe(people_tool, monkeypatch):
    """Observe mode with a trusted list that holds Jane, every count sent at once."""
    monkeypatch.setattr(get_settings(), "suppression_answer_mode", "observe")
    monkeypatch.setattr(suppression, "trusted_list", lambda: _listing(JANE))
    monkeypatch.setattr(observation, "FLUSH_S", 0.0)


async def _observed(events, name: str = observation.EVENT) -> list[dict]:
    await asyncio.gather(*(task for task in asyncio.all_tasks() if task.get_name() == observation.TASK))
    return [props for _, event, props, _ in events if event == name]


def _check(answer, *people: tuple[str, str], **kw) -> dict:
    found = observation.check(json.dumps(answer).encode(), "", frozenset(), _listing(*people), **kw)
    assert found.pop("cpu_ms") >= 0 and found.pop("prefilter_ms") >= 0
    return found


async def test_a_listed_person_in_a_list_of_people_would_be_cut(clients: AsyncClient, observe, events):
    r = await clients.get(CALL)
    assert r.status_code == 200 and r.content == ANSWER
    (event,) = await _observed(events)
    assert event.pop("cpu_ms") >= 0 and event.pop("prefilter_ms") >= 0
    assert event == {"endpoint_id": EP, "count": 1, "result": "would_cut", "rows": 1, "answer_bytes": len(ANSWER)}


@pytest.mark.parametrize("answer, reason", [
    ({"full_name": "Jane Example", "email": "jane@example.com"}, "no_row"),
    ({"people": [{"full_name": "Jane Example", "email": "jane@example.com"},
                 {"full_name": "Jane Example", "email": "jane@example.com"}]}, "one_person"),
    ({"people": [{"email": "jane@example.com"}, {"email": "omar@example.com"}]}, "no_name"),
], ids=["one_person_object", "every_row_one_person", "no_name"])
def test_a_listed_person_who_cannot_be_cut_would_be_withheld_with_the_reason(answer, reason):
    assert _check(answer, JANE) == {"result": "would_withhold", "reason": reason, "shared_rows": []}


def test_nobody_listed_is_no_hit_and_the_row_rule_does_not_run(monkeypatch):
    monkeypatch.setattr(answers, "remove", lambda *a, **kw: pytest.fail("row rule ran"))
    assert _check(PEOPLE, ("email", "nobody@example.com")) == {"result": "no_hit"}


def test_a_listed_phone_is_found_however_the_answer_writes_it():
    people = {"people": [{"full_name": "Jane Example", "phone": "(415) 555-2671"},
                         {"full_name": "Omar Example", "phone": "+1 415 555 0100"}]}
    assert _check(people, ("phone", "+14155552671"))["result"] == "would_cut"


def _office(phone_rows: int) -> dict:
    return {"people": [{"full_name": f"Person{n} Example", "email": f"p{n}@example.com",
                        "phone": "+1 415 555 2671" if n < phone_rows else f"+1 415 555 01{n:02d}"}
                       for n in range(8)]}


async def test_a_listed_value_in_more_than_a_few_rows_sends_the_alarm(observe, events, monkeypatch):
    monkeypatch.setattr(suppression, "trusted_list", lambda: _listing(("phone", "+14155552671")))
    for rows in (5, observation.SHARED_ROWS):
        observation.observe(_answered(json.dumps(_office(rows)).encode()), _response())
        await _observed(events)
    assert await _observed(events, "optout_shared_value") == [{"endpoint_id": EP, "rows": 5}]


def test_the_rows_holding_a_value_are_counted_without_the_name_test():
    text = json.dumps({"team": {"people": [{"email": "p@example.com", "phone": "+1 415 555 2671"} for _ in range(6)]}})
    emails = frozenset(one for one in answers.identifiers(text, frozenset()) if one[0] == "email")
    assert emails
    assert answers.rows_holding(text, frozenset(), [emails, frozenset({("email", "x@example.com")})]) == [6, 0]
    assert answers.rows_holding("not json", frozenset(), [emails]) == [0]


def test_many_listed_people_in_one_answer_are_counted_in_one_pass():
    people = [{"name": f"Person {n} Example", "email": f"person{n}@example.com"} for n in range(1000)]
    text = json.dumps({"people": people})
    groups = [frozenset({one}) for one in answers.identifiers(text, frozenset()) if one[0] == "email"]
    assert len(groups) == 1000
    started = time.process_time()
    counts = answers.rows_holding(text, frozenset(), groups)
    assert time.process_time() - started < 5
    assert counts == [1] * 1000


async def test_the_answer_the_charge_and_the_archive_are_the_same_as_with_the_mode_off(
        clients: AsyncClient, serve, observe, monkeypatch, events):
    seen = []
    for n, mode in enumerate(("off", "observe")):
        monkeypatch.setattr(get_settings(), "suppression_answer_mode", mode)
        before = await _balance(clients)
        r = await clients.get(f"/call/{EP}?aweme_id={n}")
        _, snaps = await _rows()
        headers = {k: v for k, v in r.headers.items() if k != "x-treg-call-id"}
        seen.append((r.content, headers, before - await _balance(clients), snaps[-1].content_hash, len(snaps) - n))
    assert seen[0] == seen[1]
    assert [e["result"] for e in await _observed(events)] == ["would_cut"]


async def test_an_own_key_answer_still_streams_and_is_counted(clients: AsyncClient, observe, events, monkeypatch):
    started, finish = [], asyncio.Event()

    async def relay(*a, **kw):
        async def chunks():
            started.append(1)
            yield ANSWER[:20]
            await finish.wait()
            yield ANSWER[20:]

        async def close():
            return None

        return UpstreamResponse(200, (), chunks(), close)

    monkeypatch.setattr(call_service, "relay", relay)
    await _own_key(clients)
    call = asyncio.create_task(clients.get(CALL))
    while not started:
        await asyncio.sleep(0)
    assert await _observed(events) == []
    finish.set()
    assert (await call).content == ANSWER
    (event,) = await _observed(events)
    assert (event["result"], event["over_limit"], event["count"]) == ("not_whole", "no", 1)
    assert event["answer_bytes"] == event["answer_bytes_max"] == len(ANSWER)
    assert event["hold_ms_max"] >= 0 and "reason" not in event


def _streamed(*chunks: bytes, fail: bool = False) -> UpstreamResponse:
    async def body():
        for chunk in chunks:
            yield chunk
        if fail:
            raise ConnectionError

    async def close():
        return None

    return UpstreamResponse(200, (), body(), close)


async def test_a_streamed_answer_over_the_hold_limit_is_counted_as_over(observe, events, monkeypatch):
    monkeypatch.setattr(observation, "_PLATFORM_BODY_MAX", 30)
    response = _streamed(ANSWER[:20], ANSWER[20:])
    observation.observe(_answered(None), response)
    assert b"".join([chunk async for chunk in response.body_stream]) == ANSWER
    (event,) = await _observed(events)
    assert (event["over_limit"], event["answer_bytes"]) == ("yes", len(ANSWER))


async def test_the_hold_time_counts_the_provider_and_not_a_slow_caller(observe, events, monkeypatch):
    async def body():
        yield ANSWER[:20]
        await asyncio.sleep(0.05)
        yield ANSWER[20:]

    async def close():
        return None

    response = UpstreamResponse(200, (), body(), close)
    observation.observe(_answered(None), response)
    async for _ in response.body_stream:
        await asyncio.sleep(0.2)
    (event,) = await _observed(events)
    assert 50 <= event["hold_ms"] < 200


async def test_a_streamed_answer_cut_short_is_counted_with_what_passed(observe, events):
    response = _streamed(ANSWER[:20], fail=True)
    observation.observe(_answered(None), response)
    with pytest.raises(ConnectionError):
        async for _ in response.body_stream:
            pass
    (event,) = await _observed(events)
    assert (event["result"], event["reason"], event["answer_bytes"]) == ("not_whole", "cut_short", 20)


async def test_with_no_trusted_list_nothing_is_scanned_and_the_skip_is_counted(
        clients: AsyncClient, observe, events, monkeypatch):
    monkeypatch.setattr(suppression, "trusted_list", lambda: None)
    monkeypatch.setattr(observation, "check", lambda *a, **kw: pytest.fail("scanned"))
    r = await clients.get(CALL)
    assert r.status_code == 200 and r.content == ANSWER
    monkeypatch.setattr(suppression, "enabled", lambda: True)
    observation.observe(_answered(ANSWER), _response())
    assert [(e["result"], e["reason"], e["count"]) for e in await _observed(events)] == [
        ("skipped", "off", 1), ("skipped", "no_list", 1)]


async def test_common_results_are_sent_as_one_count_per_minute(observe, events, monkeypatch):
    monkeypatch.setattr(suppression, "trusted_list", lambda: _listing(("email", "nobody@example.com")))
    monkeypatch.setattr(observation, "_tally", observation._Tally())
    monkeypatch.setattr(observation, "FLUSH_S", 3600.0)
    for _ in range(3):
        observation.observe(_answered(ANSWER), _response())
        await _observed(events)
    assert await _observed(events) == []
    monkeypatch.setattr(observation, "FLUSH_S", 0.0)
    observation.observe(_answered(ANSWER), _response())
    (event,) = await _observed(events)
    assert (event["result"], event["count"], event["answer_bytes"]) == ("no_hit", 4, 4 * len(ANSWER))
    assert event["cpu_ms"] >= event["cpu_ms_max"] >= 0 and event["prefilter_ms"] >= 0


async def test_one_scan_runs_at_a_time_and_the_others_are_skipped_and_counted(observe, events, monkeypatch):
    go = threading.Event()
    monkeypatch.setattr(observation, "check", lambda *a, **kw: go.wait(10) and {"result": "no_hit"})
    for _ in range(3):
        observation.observe(_answered(ANSWER), _response())
    go.set()
    found = sorted((e["result"], e.get("reason")) for e in await _observed(events))
    assert found == [("no_hit", None), ("skipped", "busy"), ("skipped", "busy")]


async def test_rehearse_and_observe_never_run_together(clients: AsyncClient, observe, events, monkeypatch):
    monkeypatch.setattr(get_settings(), "suppression_rehearse_percent", 100)
    await clients.get(CALL)
    assert [e for e in events if e[1] == "optout_answer_rehearsed"] == []
    monkeypatch.setattr(get_settings(), "suppression_answer_mode", "rehearse")
    await clients.get(CALL)
    await asyncio.gather(*(t for t in asyncio.all_tasks() if t.get_name() == rehearsal.TASK))
    assert len(await _observed(events)) == 1
    assert len([e for e in events if e[1] == "optout_answer_rehearsed"]) == 1


async def test_a_scan_error_changes_nothing_and_is_logged_by_type(
        clients: AsyncClient, observe, events, monkeypatch, caplog):
    def broken(*a, **kw):
        raise ValueError("jane@example.com")

    monkeypatch.setattr(answers, "identifiers", broken)
    r = await clients.get(CALL)
    assert r.status_code == 200 and r.content == ANSWER
    (event,) = await _observed(events)
    assert event == {"endpoint_id": EP, "count": 1, "result": "error", "answer_bytes": len(ANSWER)}
    monkeypatch.setattr(rehearsal.rules, "applies", broken)
    assert (await clients.get(CALL)).content == ANSWER
    said = [r.getMessage() for r in caplog.records if "observe" in r.getMessage()]
    assert said == ["suppression observe failed: ValueError"] * 2


async def test_no_value_digest_answer_key_or_team_in_any_event_or_log(
        clients: AsyncClient, observe, events, monkeypatch, caplog):
    caplog.set_level("DEBUG", logger="treg.suppression")
    odd = {"zzvendorkey": [{"full_name": f"Jane{n} Example", "email": f"jane{n}@example.com",
                            "zzphone": "+1 415 555 2671"} for n in range(5)]}
    monkeypatch.setattr(call_service, "relay", _fake_relay(200, json.dumps(odd).encode()))
    against = _listing(("phone", "+14155552671"))
    monkeypatch.setattr(suppression, "trusted_list", lambda: against)
    await clients.get(CALL)
    await _observed(events)
    sent = [(who, event, props, extra) for who, event, props, extra in events if event.startswith("optout_")]
    assert {event for _, event, _, _ in sent} == {observation.EVENT, "optout_shared_value"}
    assert all(who == analytics.SERVER_DISTINCT_ID and extra == {} for who, _, _, extra in sent)
    written = json.dumps([props for _, _, props, _ in sent]) + " ".join(
        r.getMessage() for r in caplog.records if r.name == "treg.suppression")
    for secret in ("jane", "Jane", "zz", "4155", "2671", *(digest for _, digest in against[1])):
        assert secret not in written
