"""Enforce mode on async jobs: a job's result is checked against the people opt-out list when a
caller polls it, when the worker reads it, and when a free result download is read. Every person
is made up."""
from __future__ import annotations

import asyncio
import json
from datetime import timedelta

import pytest
from sqlmodel import select

from treg import analytics, archive
from treg.application import asynctasks as task_app
from treg.application.call import async_bridge
from treg.application.call import route as call_route
from treg.application.call import service as call_service
from treg.application.call import suppression
from treg.application.call.types import CallFailure
from treg.config import get_settings
from treg.domain import asynctasks
from treg.domain.catalog import store as catalog_store
from treg.infra.db import session_maker
from treg.models import AsyncResourceRecord, AsyncTaskRecord, Hold, LedgerEntry
from treg.timeutil import utcnow_naive

from test_bounceban_async import (EMAIL, STATUS, TASK, VERIFY, VERIFYING, Upstream, _balance, _finished,
                                  _tasks, _upstream, bounceban_on, fast_polls)  # noqa: F401
from test_suppression_answer import JANE
from test_suppression_call import _block, suppression_on  # noqa: F401
from test_suppression_roads import enforce  # noqa: F401

OMAR = {"full_name": "Omar Example", "email": "omar@example.com"}
LISTED = {"full_name": "Jane Example", "email": "jane@example.com"}


def _found(people: list[dict]) -> dict:
    return {**_finished("deliverable"), "people": people}


async def _entries(call_id: str) -> list[str]:
    async with session_maker() as db:
        return sorted(e.kind for e in (await db.execute(select(LedgerEntry).where(
            LedgerEntry.call_id == call_id))).scalars() if e.kind in ("reserve", "settle", "release"))


async def _submitted(clients, monkeypatch, polls: list[dict]) -> str:
    """Jane listed, and a BounceBan check of someone else still `verifying`: its hold stays open
    until the result."""
    await _block(*JANE)
    monkeypatch.setattr(call_service, "relay", Upstream(VERIFYING, polls))
    submitted = await clients.get(f"/call/{VERIFY}", params={"email": EMAIL})
    assert submitted.status_code == 200, submitted.text
    return submitted.headers["x-treg-call-id"]


async def _archived(call_id: str) -> bytes | None:
    await archive.drain()
    return (await archive.load_terminal_responses([(call_id, VERIFY)])).get(call_id)


@pytest.fixture
def recording(monkeypatch):
    monkeypatch.setattr(get_settings(), "archive_mode", "shadow")


@pytest.fixture
def events(monkeypatch) -> list[tuple[str, dict]]:
    seen: list[tuple[str, dict]] = []
    monkeypatch.setattr(analytics, "capture", lambda who, name, props=None, **kw: seen.append((name, props or {})))
    return seen


# --- a caller's poll of a job charged when it finishes ---

async def test_a_polled_result_loses_the_listed_persons_row_and_settles_as_normal(
        clients, monkeypatch, bounceban_on, enforce, recording):
    call_id = await _submitted(clients, monkeypatch, [_found([LISTED, OMAR])])
    before = await _balance(clients)
    polled = await clients.get(f"/call/{STATUS}", params={"id": TASK})
    assert polled.status_code == 200, polled.text
    assert polled.json()["people"] == [OMAR] and "jane" not in polled.text
    assert polled.headers["X-Treg-Opted-Out-Rows"] == "1"
    [task] = await _tasks()
    assert task.status == asynctasks.SETTLED and task.settled_micro == task.reserved_micro > 0
    assert before - await _balance(clients) == 0, "the hold was taken at submission"
    assert await _entries(call_id) == ["reserve", "settle"]
    stored = await _archived(call_id)
    assert stored is not None and b"jane" not in stored and b"omar" in stored


async def test_a_polled_result_naming_a_listed_person_releases_the_job_once(
        clients, monkeypatch, bounceban_on, enforce, recording, events):
    start = await _balance(clients)
    call_id = await _submitted(clients, monkeypatch, [{**_finished("deliverable"), **LISTED}])
    polled = await clients.get(f"/call/{STATUS}", params={"id": TASK})
    assert polled.status_code == 451, polled.text
    detail = polled.json()["detail"]
    assert detail["error"] == "opted_out_answer" and "jane" not in polled.text.lower()
    assert detail["message"].startswith("The result names a person")
    assert "did not charge you" in detail["message"] and detail["job_call_id"] == call_id
    again = await clients.get(f"/call/{STATUS}", params={"id": TASK})
    assert again.status_code == 451 and "did not charge you" in again.json()["detail"]["message"]
    [task] = await _tasks()
    assert task.status == asynctasks.RELEASED and task.settled_micro == 0
    assert task.error == task_app.WITHHELD_ERROR
    assert await _entries(call_id) == ["release", "reserve"]
    assert await _balance(clients) == start
    assert await _archived(call_id) is None
    assert [p for name, p in events if name == "optout_answer_job"] == [
        {"endpoint_id": STATUS, "road": "poll", "paid_before": False}]
    result = (await clients.get(f"/calls/{call_id}/result")).json()
    assert result["stored"] is False and result["note"].startswith("withheld:")


async def test_a_result_withheld_after_the_job_was_charged_says_so(
        clients, monkeypatch, bounceban_on, enforce, events):
    await _block("email", "someone@example.org")
    monkeypatch.setattr(call_service, "relay", Upstream(VERIFYING, [{**_finished("deliverable"), **LISTED}]))
    submitted = await clients.get(f"/call/{VERIFY}", params={"email": EMAIL})
    call_id = submitted.headers["x-treg-call-id"]
    assert (await clients.get(f"/call/{STATUS}", params={"id": TASK})).status_code == 200  # not yet listed
    await _block(*JANE)
    polled = await clients.get(f"/call/{STATUS}", params={"id": TASK})
    assert polled.status_code == 451
    message = polled.json()["detail"]["message"]
    assert "did not charge you" not in message and "charged when it finished" in message
    assert await _entries(call_id) == ["reserve", "settle"]
    assert ("optout_answer_job", {"endpoint_id": STATUS, "road": "poll", "paid_before": True}) in events


# --- a job charged when it started: its result read by id ---

@pytest.fixture
def icypeas_on(monkeypatch):
    monkeypatch.setenv("TREG_PLATFORM_KEY_ICYPEAS", "PLATFORM-ICYPEAS")
    monkeypatch.setenv("TREG_PLATFORM_PROVIDERS", "icypeas")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


async def test_a_withheld_result_of_a_job_charged_at_submission_is_counted_as_paid_before(
        clients, monkeypatch, icypeas_on, enforce, events):
    org_id = (await clients.get("/orgs")).json()[0]["org_id"]
    async with session_maker() as db:
        db.add(AsyncResourceRecord(org_id=org_id, provider="icypeas", resource_kind="search",
                                   resource_id="search-1", source_call_id="started-job"))
        await db.commit()
    await _block(*JANE)
    monkeypatch.setattr(call_service, "relay", lambda *a, **kw: _relayed(
        200, {"items": [{"_id": "search-1", "status": "FOUND", "results": LISTED}]}, kw))
    before = await _balance(clients)
    read = await clients.post("/call/icypeas.search.results.read", json={"id": "search-1"})
    assert read.status_code == 451, read.text
    detail = read.json()["detail"]
    assert detail["error"] == "opted_out_answer" and "did not charge you" not in detail["message"]
    assert "charged when it started" in detail["message"] and "support" in detail["message"]
    assert detail["job_call_id"] == "started-job"
    assert await _balance(clients) == before
    assert ("optout_answer_job", {"endpoint_id": "icypeas.search.results.read", "road": "fetch",
                                  "paid_before": True}) in events


async def _relayed(status: int, document: dict, kwargs: dict):
    if before := kwargs.get("before_outbound"):
        await before()
    return _upstream(status, document)


# --- a free result download is read whole and checked, not streamed ---

DOWNLOAD = "dataforseo.x.ai-optimization-chat-gpt-llm-responses-models"


@pytest.fixture
def download_on(monkeypatch):
    """A free platform read with nothing to settle or own, which streams; labelled a people row."""
    monkeypatch.setenv("TREG_PLATFORM_KEY_DATAFORSEO", "login:password")
    monkeypatch.setenv("TREG_PLATFORM_PROVIDERS", "dataforseo")
    get_settings.cache_clear()
    monkeypatch.setitem(catalog_store.load().by_id[DOWNLOAD], "people_data", True)
    yield
    get_settings.cache_clear()


async def test_a_free_people_download_is_read_whole_and_cut(clients, monkeypatch, download_on, enforce):
    await _block(*JANE)
    monkeypatch.setattr(call_service, "relay", lambda *a, **kw: _relayed(200, {"data": [LISTED, OMAR]}, kw))
    got = await clients.get(f"/call/{DOWNLOAD}")
    assert got.status_code == 200, got.text
    assert got.json() == {"data": [OMAR]} and got.headers["X-Treg-Opted-Out-Rows"] == "1"


async def test_a_free_people_download_over_the_bound_is_withheld(clients, monkeypatch, download_on, enforce):
    await _block(*JANE)
    big = {"data": [OMAR], "pad": "x" * (8 * 1024 * 1024)}
    monkeypatch.setattr(call_service, "relay", lambda *a, **kw: _relayed(200, big, kw))
    got = await clients.get(f"/call/{DOWNLOAD}")
    assert got.status_code == 502, got.text
    assert "x" * 100 not in got.text


# --- the worker ---

async def _due(call_id: str, monkeypatch, document: dict) -> None:
    async with session_maker() as db:
        row = await db.get(AsyncTaskRecord, call_id)
        row.next_check_at = utcnow_naive() - timedelta(seconds=1)
        await db.commit()

    async def poll(row, client):
        return 200, json.dumps(document).encode()
    monkeypatch.setattr(task_app, "_poll", poll)


async def test_the_worker_releases_a_job_whose_result_names_a_listed_person(
        clients, monkeypatch, bounceban_on, enforce, recording, events):
    start = await _balance(clients)
    call_id = await _submitted(clients, monkeypatch, [VERIFYING])
    await _due(call_id, monkeypatch, {**_finished("deliverable"), **LISTED})
    assert (await task_app.settle_due()).released == 1
    [task] = await _tasks()
    assert task.status == asynctasks.RELEASED and task.error == task_app.WITHHELD_ERROR
    assert await _entries(call_id) == ["release", "reserve"]
    assert await _balance(clients) == start
    assert await _archived(call_id) is None
    assert ("optout_answer_job", {"endpoint_id": VERIFY, "road": "worker", "paid_before": False}) in events


async def test_the_worker_settles_a_cut_result_and_archives_only_the_cut(
        clients, monkeypatch, bounceban_on, enforce, recording):
    call_id = await _submitted(clients, monkeypatch, [VERIFYING])
    await _due(call_id, monkeypatch, _found([LISTED, OMAR]))
    assert (await task_app.settle_due()).settled == 1
    [task] = await _tasks()
    assert task.status == asynctasks.SETTLED and task.settled_micro == task.reserved_micro > 0
    assert await _entries(call_id) == ["reserve", "settle"]
    stored = await _archived(call_id)
    assert stored is not None and b"jane" not in stored and b"omar" in stored


async def test_the_worker_waits_while_the_list_is_not_trusted(
        clients, monkeypatch, bounceban_on, enforce, recording):
    call_id = await _submitted(clients, monkeypatch, [VERIFYING])
    await _due(call_id, monkeypatch, _found([LISTED, OMAR]))
    monkeypatch.setattr(suppression, "trusted_list", lambda: None)
    assert (await task_app.settle_due()).backed_off == 1
    [task] = await _tasks()
    assert task.status == asynctasks.PENDING
    async with session_maker() as db:
        assert await db.get(Hold, call_id) is not None
    assert await _entries(call_id) == ["reserve"]
    assert await _archived(call_id) is None


async def test_the_worker_loads_the_list_before_its_first_poll(
        clients, monkeypatch, bounceban_on, enforce):
    call_id = await _submitted(clients, monkeypatch, [VERIFYING])
    await _due(call_id, monkeypatch, {**_finished("deliverable"), **LISTED})
    suppression.reset()  # a fresh worker process: nothing read yet
    assert not suppression.loaded()
    assert (await task_app.settle_due()).released == 1
    assert suppression.loaded()


async def test_a_caller_poll_and_the_worker_on_the_same_result_release_once(
        clients, monkeypatch, bounceban_on, enforce):
    start = await _balance(clients)
    finished = {**_finished("deliverable"), **LISTED}
    call_id = await _submitted(clients, monkeypatch, [finished])
    await _due(call_id, monkeypatch, finished)
    polled, tick = await asyncio.gather(clients.get(f"/call/{STATUS}", params={"id": TASK}),
                                        task_app.settle_due())
    assert polled.status_code == 451
    assert "did not charge you" in polled.json()["detail"]["message"]
    [task] = await _tasks()
    assert task.status == asynctasks.RELEASED
    assert await _entries(call_id) == ["release", "reserve"]
    assert await _balance(clients) == start


# --- a routed call that waited for an async child ---

async def test_a_routed_async_childs_withheld_result_ends_the_call_and_releases_the_job(
        clients, monkeypatch, bounceban_on, fast_polls, enforce):
    start = await _balance(clients)
    upstream = Upstream(VERIFYING, [VERIFYING, {**_finished("deliverable"), **LISTED}])
    monkeypatch.setattr(call_service, "relay", upstream)
    await _block(*JANE)
    result = await clients.post("/call/treg.people.email.verify",
                                headers={"X-Treg-Route-Prefer": "bounceban"}, json={"email": EMAIL})
    assert result.status_code == 451, result.text
    assert result.json()["detail"]["error"] == "opted_out_answer"
    assert "other" not in upstream.seen, "no other provider is asked"
    [task] = await _tasks()
    assert task.status == asynctasks.RELEASED
    assert await _entries(task.call_id) == ["release", "reserve"]
    assert await _balance(clients) == start


async def test_a_routed_call_that_ends_451_after_an_async_child_finished_releases_that_job(
        clients, monkeypatch, bounceban_on, fast_polls, enforce):
    start = await _balance(clients)
    await _block(*JANE)
    finished = _finished("deliverable")
    monkeypatch.setattr(call_service, "relay", Upstream(VERIFYING, [VERIFYING, finished]))
    real = call_route._run_routed

    async def then_refused(parent, *a, **kw):
        response, spent = await real(parent, *a, **kw)
        [task] = await _tasks()
        assert task.status == asynctasks.PENDING, "the router holds the finished task open"
        from treg.application.call import suppression_answer
        raise suppression_answer.opted_out(False)  # a later child (a check, an upgrade) withheld

    monkeypatch.setattr(call_route, "_run_routed", then_refused)
    result = await clients.post("/call/treg.people.email.verify",
                                headers={"X-Treg-Route-Prefer": "bounceban"}, json={"email": EMAIL})
    assert result.status_code == 451, result.text
    [task] = await _tasks()
    assert task.status == asynctasks.RELEASED and task.settled_micro == 0
    assert await _entries(task.call_id) == ["release", "reserve"]
    assert await _balance(clients) == start


async def test_a_routed_call_that_answers_settles_its_async_child_at_the_price_it_showed(
        clients, monkeypatch, bounceban_on, fast_polls, enforce):
    await _block(*JANE)
    monkeypatch.setattr(call_service, "relay", Upstream(VERIFYING, [VERIFYING, _finished("deliverable")]))
    before = await _balance(clients)
    result = await clients.post("/call/treg.people.email.verify",
                                headers={"X-Treg-Route-Prefer": "bounceban"}, json={"email": EMAIL})
    assert result.status_code == 200, result.text
    [task] = await _tasks()
    assert task.status == asynctasks.SETTLED and task.settled_micro > 0
    assert await _entries(task.call_id) == ["reserve", "settle"]
    assert int(result.headers["X-Treg-Cost-Micro"]) == task.settled_micro == before - await _balance(clients)


async def test_a_task_look_reports_the_withheld_result_as_a_final_poll_failure(
        clients, monkeypatch, bounceban_on, enforce):
    call_id = await _submitted(clients, monkeypatch, [{**_finished("deliverable"), **LISTED}])
    look = (await clients.get(f"/tasks/{call_id}")).json()
    assert look["state"] == "error" and look["error"]["http_status"] == 451
    assert look["error"]["retryable"] is False and "jane" not in json.dumps(look).lower()
    [task] = await _tasks()
    assert task.status == asynctasks.RELEASED
    assert await _entries(call_id) == ["release", "reserve"]


@pytest.mark.parametrize("kind, ends", [("opted_out_answer", True), ("suppression_answer_unreadable", True),
                                        ("suppression_answer_timeout", False)])
async def test_a_routed_wait_ends_on_a_withheld_result_that_released_the_task(kind, ends):
    descriptor = dict(catalog_store.load().by_id[VERIFY]["async"], interval=0.05, max_age=0.3)
    polls = 0

    async def poll(task_id, attempt):
        nonlocal polls
        polls += 1
        raise CallFailure(kind, status_code=451, detail={"error": kind})

    if ends:
        with pytest.raises(CallFailure) as stopped:
            await async_bridge.await_terminal(descriptor, json.dumps(VERIFYING).encode(), poll, timeout_s=60)
        assert stopped.value.kind == kind and polls == 1
    else:
        waited = await async_bridge.await_terminal(descriptor, json.dumps(VERIFYING).encode(), poll, timeout_s=60)
        assert waited.outcome == "pending" and polls > 1
