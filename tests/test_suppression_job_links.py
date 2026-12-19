"""Enforce mode on a job's direct result links: a status answer's link to the result file on the
provider's own server is replaced when the job comes from a people row, or from no row treg knows,
so a people result is read only through treg. Every job and link is made up."""
from __future__ import annotations

import json

import pytest

from treg import archive
from treg.application import asynctasks as task_app
from treg.application.call import service as call_service
from treg.application.call import suppression_answer
from treg.config import get_settings
from treg.domain import asynctasks
from treg.domain.catalog import store as catalog_store
from treg.domain.suppression import links
from treg.infra.db import session_maker
from treg.models import AsyncResourceRecord, AsyncTaskRecord, CallRecord, CallTask
from treg.timeutil import utcnow_naive

from test_suppression_call import _block, suppression_on  # noqa: F401
from test_suppression_jobs import _relayed, recording  # noqa: F401
from test_suppression_roads import enforce  # noqa: F401

JOBS = "companyenrich.jobs.get"
PEOPLE_START = "companyenrich.people.search.async.start"
COMPANY_START = "companyenrich.companies.enrich.bulk.start"
READ_WITH = "companyenrich.people.search.async.results"
CANCEL = "companyenrich.jobs.cancel"
LIST = "companyenrich.jobs.list"
JOB = "0000aaaa-1111-2222-3333-444455556666"
SIGNATURE = "made-up-signature-7f3c"
STATUS = {"id": JOB, "kind": "export", "status": "completed", "creditsCharged": 2,
          "resultsUrl": f"https://files.example.com/{JOB}/results?sig={SIGNATURE}",
          "rawResultsUrl": f"https://files.example.com/{JOB}/raw?sig={SIGNATURE}"}


@pytest.fixture
def companyenrich_on(monkeypatch):
    monkeypatch.setenv("TREG_PLATFORM_KEY_COMPANYENRICH", "PLATFORM-COMPANYENRICH")
    monkeypatch.setenv("TREG_PLATFORM_PROVIDERS", "companyenrich")
    get_settings.cache_clear()
    rule = {"paths": ["resultsUrl", "rawResultsUrl"], "read_with": READ_WITH}
    by_id = catalog_store.load().by_id
    for row, paths in ((JOBS, rule["paths"]), (CANCEL, rule["paths"]),
                       (LIST, ["items.resultsUrl", "items.rawResultsUrl"])):
        monkeypatch.setitem(by_id[row], "people_data", True)
        monkeypatch.setitem(by_id[row], "result_links", {**rule, "paths": paths})
    yield
    get_settings.cache_clear()


async def _job_of(clients, start: str) -> None:
    """The team owns JOB on treg's key, started by `start`."""
    org_id = (await clients.get("/orgs")).json()[0]["org_id"]
    async with session_maker() as db:
        db.add(AsyncResourceRecord(org_id=org_id, provider="companyenrich", resource_kind="batch",
                                   resource_id=JOB, source_call_id="job-start"))
        db.add(CallTask(call_id="job-start", org_id=org_id, endpoint_id=start, task_id=JOB))
        await db.commit()


async def _status(clients, monkeypatch) -> dict:
    monkeypatch.setattr(call_service, "relay", lambda *a, **kw: _relayed(200, STATUS, kw))
    got = await clients.get(f"/call/{JOBS}", params={"id": JOB})
    assert got.status_code == 200, got.text
    assert "X-Treg-Opted-Out-Rows" not in got.headers
    return got.json()


async def test_a_people_jobs_direct_links_are_replaced_and_the_rest_kept(
        clients, monkeypatch, companyenrich_on, enforce):
    await _block("email", "someone@example.org")
    await _job_of(clients, PEOPLE_START)
    answer = await _status(clients, monkeypatch)
    assert answer == {**STATUS, "resultsUrl": links.note(READ_WITH), "rawResultsUrl": links.note(READ_WITH)}
    assert READ_WITH in answer["resultsUrl"] and SIGNATURE not in json.dumps(answer)


async def test_a_company_jobs_links_stay(clients, monkeypatch, companyenrich_on, enforce):
    await _block("email", "someone@example.org")
    await _job_of(clients, COMPANY_START)
    assert await _status(clients, monkeypatch) == STATUS


async def test_outside_enforce_a_people_jobs_links_stay(clients, monkeypatch, companyenrich_on, suppression_on):
    await _block("email", "someone@example.org")
    await _job_of(clients, PEOPLE_START)
    assert await _status(clients, monkeypatch) == STATUS


@pytest.mark.parametrize("started_by, replaced", [(None, 2), ("companyenrich.no-such-row", 2),
                                                  (PEOPLE_START, 2), (COMPANY_START, 0)])
async def test_a_job_treg_cannot_place_loses_its_links(clients, companyenrich_on, enforce, started_by, replaced):
    await _block("email", "someone@example.org")
    checked = await suppression_answer.check_answer(
        catalog_store.load().by_id[JOBS], json.dumps(STATUS).encode(), content_type="application/json",
        content_encoding="", own_key=True, job_endpoint_id=started_by)
    assert checked.links == replaced and checked.removed == 0
    assert (SIGNATURE.encode() in checked.body) is (replaced == 0)


@pytest.mark.parametrize("start, replaced", [(PEOPLE_START, True), (COMPANY_START, False)])
async def test_a_cancel_answer_follows_the_same_rule(clients, monkeypatch, companyenrich_on, enforce, start, replaced):
    await _block("email", "someone@example.org")
    await _job_of(clients, start)
    monkeypatch.setattr(call_service, "relay", lambda *a, **kw: _relayed(200, STATUS, kw))
    got = await clients.post(f"/call/{CANCEL}", params={"id": JOB})
    assert got.status_code == 200, got.text
    assert (SIGNATURE in got.text) is not replaced


async def test_a_list_of_jobs_loses_every_link_it_cannot_place(clients, companyenrich_on, enforce):
    """Each item is its own job, and the list's call names none of them: every link goes."""
    await _block("email", "someone@example.org")
    listed = {"items": [STATUS, {**STATUS, "id": "other-job"}], "nextCursor": None}
    checked = await suppression_answer.check_answer(
        catalog_store.load().by_id[LIST], json.dumps(listed).encode(), content_type="application/json",
        content_encoding="", own_key=True)
    assert checked.links == 4 and SIGNATURE.encode() not in checked.body
    assert [item["id"] for item in json.loads(checked.body)["items"]] == [JOB, "other-job"]


# --- the activity view of a task archived before enforce mode ---

async def _settled_task(clients, start: str) -> str:
    """A settled task of `start` whose terminal answer was archived with its links."""
    org_id = (await clients.get("/orgs")).json()[0]["org_id"]
    call_id = f"task-{start}"
    async with session_maker() as db:
        db.add(AsyncTaskRecord(
            call_id=call_id, org_id=org_id, provider="companyenrich", endpoint_id=start, task_id=JOB,
            reserved_micro=1000, settled_micro=1000, status=asynctasks.SETTLED,
            descriptor=catalog_store.load().by_id[start]["async"], next_check_at=utcnow_naive()))
        db.add(CallRecord(org_id=org_id, user_email="someone@example.org", tool_name=start, method="POST",
                          path="/", status_code=200, endpoint_id=start, provider="companyenrich",
                          credential_tier="platform", call_ref=call_id))
        await db.commit()
    await archive.store_terminal_response(call_id, "companyenrich", start, 200, json.dumps(STATUS).encode())
    await archive.drain()
    return call_id


@pytest.mark.parametrize("start, shown", [(PEOPLE_START, False), (COMPANY_START, True)])
async def test_the_activity_view_shows_a_people_jobs_link_never(
        clients, companyenrich_on, enforce, recording, start, shown):
    await _block("email", "someone@example.org")
    call_id = await _settled_task(clients, start)
    org_id = (await clients.get("/orgs")).json()[0]["org_id"]
    view = (await task_app.views_for(org_id, [call_id]))[call_id]
    assert view["result_url"] == (STATUS["resultsUrl"] if shown else None)
    result = (await clients.get(f"/calls/{call_id}/result")).json()
    assert result["stored"] is True and (SIGNATURE in json.dumps(result)) is shown


async def test_the_activity_view_hides_an_archived_answer_that_names_a_listed_person(
        clients, companyenrich_on, enforce, recording):
    await _block("email", "jane@example.com")
    org_id = (await clients.get("/orgs")).json()[0]["org_id"]
    call_id = f"task-{COMPANY_START}"
    async with session_maker() as db:
        db.add(AsyncTaskRecord(
            call_id=call_id, org_id=org_id, provider="companyenrich", endpoint_id=COMPANY_START, task_id=JOB,
            reserved_micro=1000, settled_micro=1000, status=asynctasks.SETTLED,
            descriptor=catalog_store.load().by_id[COMPANY_START]["async"], next_check_at=utcnow_naive()))
        await db.commit()
    named = {**STATUS, "owner": {"full_name": "Jane Example", "email": "jane@example.com"}}
    await archive.store_terminal_response(call_id, "companyenrich", COMPANY_START, 200, json.dumps(named).encode())
    await archive.drain()
    view = (await task_app.views_for(org_id, [call_id]))[call_id]
    assert view["result_url"] is None and view["fetch_command"] is None


async def test_outside_enforce_the_activity_view_is_unchanged(clients, companyenrich_on, suppression_on, recording):
    call_id = await _settled_task(clients, PEOPLE_START)
    org_id = (await clients.get("/orgs")).json()[0]["org_id"]
    assert (await task_app.views_for(org_id, [call_id]))[call_id]["result_url"] == STATUS["resultsUrl"]
