"""`Org.first_free_call_at`: a served sponsored call marks its team once, beside the call, and never
touches `Org.first_call_at` or the ads conversion that reads it."""
from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import datetime
from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy import event, text, update
from sqlmodel import select

from treg import policy
from treg.application.call import first_free_call
from treg.application.call import service as call_service
from treg.application.call import sponsored as sponsored_call
from treg.infra.db import _admin_engine, _background_engine, _engine as engine, admin_session_maker, session_maker
from treg.models import AdConversion, Org
from treg.routers import sponsored as sponsored_routes

from test_adsconv import ads_enabled  # noqa: F401 - fixture reuse
from test_routing import _relay_by_provider
from test_sponsored_call import (  # noqa: F401 - fixture reuse
    EP, QUERY, _nothing_recorded, _org_id, _statements, forwarding, free, platform_on, sponsor)
from test_sponsored_forward import sponsored_service  # noqa: F401 - fixture reuse
from test_sponsored_routed import JOBS, PAID_JOBS, jobs_on  # noqa: F401 - fixture reuse
from test_sponsored_service import _member, clock  # noqa: F401 - fixture reuse


async def _org(clients) -> Org:
    await first_free_call.drain()
    async with session_maker() as db:
        return await db.get(Org, await _org_id(clients))


async def _set(clients, **values) -> None:
    async with session_maker() as db:
        await db.execute(update(Org).where(Org.id == await _org_id(clients)).values(**values))
        await db.commit()


def _writes(seen: list[str]) -> list[str]:
    return [s for s in seen if "first_free_call_at=" in s.replace(" ", "")]


async def test_a_served_free_call_marks_the_team_and_getting_started_says_so(
        clients, sponsored_service, platform_on, sponsor):
    org_id = await _org_id(clients)
    path = f"/orgs/{org_id}/first-call"
    assert (await clients.get(path)).json()["first_call"] is None
    r = await clients.get(f"/call/{EP}:free", params=QUERY)
    assert r.status_code == 200, r.text
    org = await _org(clients)
    assert org.first_free_call_at is not None and org.first_call_at is None
    assert (await clients.get(path)).json() == {"connected": True, "first_call": {
        "tool": None, "at": org.first_free_call_at.isoformat(), "free": True}}
    await _nothing_recorded(org_id)


async def test_a_paid_first_call_is_shown_before_a_free_one(clients):
    paid, given = datetime(2026, 2, 2), datetime(2026, 1, 1)
    await _set(clients, first_call_at=paid, first_free_call_at=given)
    body = (await clients.get(f"/orgs/{await _org_id(clients)}/first-call")).json()
    assert body == {"connected": True, "first_call": {"tool": None, "at": paid.isoformat()}}


async def test_the_ads_conversion_still_waits_for_a_paid_first_call(
        clients, free, platform_on, sponsor, ads_enabled):
    await _set(clients, ad_gclid="CLICK")

    async def queued() -> list[str]:
        async with session_maker() as db:
            return list((await db.execute(select(AdConversion.action).where(
                AdConversion.org_id == await _org_id(clients), AdConversion.action == "first_call"))).scalars())
    assert (await free.get(f"/call/{EP}", params=QUERY)).status_code == 200
    assert (await _org(clients)).first_free_call_at is not None
    assert await queued() == []
    assert (await clients.get(f"/call/{EP}", params=QUERY)).status_code == 200
    assert (await _org(clients)).first_call_at is not None
    assert await queued() == ["first_call"]


async def test_a_paid_call_does_not_set_it(clients, platform_on, sponsor):
    assert (await clients.get(f"/call/{EP}", params=QUERY)).status_code == 200
    org = await _org(clients)
    assert org.first_call_at is not None and org.first_free_call_at is None


@pytest.mark.parametrize("answer", [
    policy.SponsorRefusal(status=429, reason="org_daily", message="Used up for today."),
    policy.SPONSOR_UNAVAILABLE,
])
async def test_a_refused_call_does_not_count(clients, free, platform_on, sponsor, answer):
    sponsor["answer"] = answer
    assert (await free.get(f"/call/{EP}", params=QUERY)).status_code == answer.status
    assert (await _org(clients)).first_free_call_at is None


@pytest.mark.parametrize("status", [400, 429, 500])
async def test_an_upstream_failure_does_not_count(clients, free, platform_on, sponsor, monkeypatch, status):
    monkeypatch.setattr(call_service, "relay", _relay_by_provider({"*": [(status, {"data": []})]}, []))
    assert (await free.get(f"/call/{EP}", params=QUERY)).status_code == status
    assert (await _org(clients)).first_free_call_at is None


async def test_a_timeout_does_not_count_and_a_later_served_call_does(clients, free, platform_on, sponsor, monkeypatch):
    async def slow(*args, **kwargs):
        raise httpx.ReadTimeout("slow")
    with monkeypatch.context() as m:
        m.setattr(call_service, "relay", slow)
        assert (await free.get(f"/call/{EP}", params=QUERY)).status_code == 502
    assert (await _org(clients)).first_free_call_at is None
    assert (await free.get(f"/call/{EP}", params=QUERY)).status_code == 200
    assert (await _org(clients)).first_free_call_at is not None


async def test_a_caller_with_no_team_is_refused_and_nothing_is_written(clients, free, platform_on, sponsor):
    with _statements() as seen:
        r = await free.get(f"/call/{EP}", params=QUERY, headers={"X-Treg-Token": "nobody"})
        await first_free_call.drain()
    assert r.status_code == 401 and _writes(seen) == []


@pytest.mark.parametrize("sponsor", [[PAID_JOBS]], indirect=True)
@pytest.mark.parametrize(("identity", "jobs", "marked"), [
    ({"ats": "greenhouse", "board": "stripe"}, 1, True),    # the child priced at $0
    ({"ats": "greenhouse", "board": "stripe"}, 0, False),
    ({"domain": "stripe.com"}, 1, True),                    # the child the pool pays for
])
async def test_a_routed_free_call_counts_when_it_found_an_answer(
        clients, free, jobs_on, sponsor, monkeypatch, identity, jobs, marked):
    row = {"id": 1, "title": "Engineer", "job_title": "Engineer", "absolute_url": "https://example.com/1"}
    monkeypatch.setattr(call_service, "relay", _relay_by_provider(
        {"*": [(200, {"jobs": [row] * jobs, "total_count": jobs})] * 3}, []))
    r = await free.post(f"/call/{JOBS}", json=identity)
    assert r.status_code == 200, r.text
    assert ((await _org(clients)).first_free_call_at is not None) is marked


# ---- once, and never in the call's way ---------------------------------------------------------------

async def test_it_is_written_once_and_later_calls_write_nothing(clients, free, platform_on, sponsor, clock, monkeypatch):
    monkeypatch.setattr(first_free_call, "_clock", lambda: clock[0])
    with _statements() as seen:
        await asyncio.gather(*(free.get(f"/call/{EP}", params=QUERY) for _ in range(5)))
        first = (await _org(clients)).first_free_call_at
        assert len(_writes(seen)) == 1
        clock[0] += 61   # the kept caller is read again, and now carries the time
        assert (await free.get(f"/call/{EP}", params=QUERY)).status_code == 200
        clock[0] += first_free_call.ASK_AGAIN_S
        assert (await free.get(f"/call/{EP}", params=QUERY)).status_code == 200
        await first_free_call.drain()
    assert len(_writes(seen)) == 1
    assert (await _org(clients)).first_free_call_at == first


async def test_another_processs_earlier_mark_is_kept(clients, free, platform_on, sponsor):
    assert (await free.get("/healthz")).status_code == 200
    given = datetime(2026, 1, 1)
    org_id = await _org_id(clients)
    await _set(clients, first_free_call_at=given)
    await first_free_call._record(org_id)
    assert (await _org(clients)).first_free_call_at == given


async def test_a_failed_write_leaves_the_answer_alone_and_a_later_call_makes_it_up(
        clients, free, platform_on, sponsor, clock, monkeypatch, caplog):
    monkeypatch.setattr(first_free_call, "_clock", lambda: clock[0])

    def refused():
        raise ConnectionRefusedError("down")
    with monkeypatch.context() as m:
        m.setattr(first_free_call, "background_session_maker", refused)
        for _ in range(3):
            assert (await free.get(f"/call/{EP}", params=QUERY)).status_code == 200
        await first_free_call.drain()
    assert len([line for line in caplog.messages if "first_free_call_unwritten" in line]) == 1
    assert (await _org(clients)).first_free_call_at is None
    clock[0] += first_free_call.ASK_AGAIN_S
    assert (await free.get(f"/call/{EP}", params=QUERY)).status_code == 200
    assert (await _org(clients)).first_free_call_at is not None


async def test_the_answer_does_not_wait_for_the_write_and_the_writes_are_bounded(
        clients, free, platform_on, sponsor, monkeypatch):
    held, asked = asyncio.Event(), []

    async def stuck(org_id):
        asked.append(org_id)
        await held.wait()
    monkeypatch.setattr(first_free_call, "_record", stuck)
    r = await asyncio.wait_for(free.get(f"/call/{EP}", params=QUERY), 5)
    assert r.status_code == 200 and not held.is_set()
    caller = next(iter(free.app.state.sponsored_callers._known.values()))[1][0]
    for n in range(10):
        first_free_call.note(replace(caller, membership=replace(caller.membership, org_id=1000 + n)))
    await asyncio.sleep(0)
    assert len(asked) == first_free_call.MAX_WRITES
    assert 1009 not in first_free_call._asked, "a team left out is asked about on its next free call"
    held.set()
    await first_free_call.drain()


@pytest.fixture
def mark_sent():
    """Set when a mark's UPDATE is about to be sent, with the engine that lent its connection."""
    sent, engines = asyncio.Event(), {e.sync_engine for e in (engine, _admin_engine, _background_engine)}
    sent.lent_by = None

    def note(conn, cursor, statement, *args):
        if _writes([statement.lower()]):
            sent.lent_by = conn.engine
            sent.set()
    for each in engines:
        event.listen(each, "before_cursor_execute", note)
    yield sent
    for each in engines:
        event.remove(each, "before_cursor_execute", note)


@pytest.mark.skipif(engine.dialect.name != "postgresql", reason="row locks")
async def test_free_calls_keep_answering_while_a_mark_waits(
        clients, free, platform_on, sponsor, mark_sent, monkeypatch):
    """The mark waits on the team's locked row with no connection of the pool the calls read from."""
    # Neither the mark nor a caller's read gives up because the machine is slow.
    monkeypatch.setattr(first_free_call, "WRITE_TIMEOUT_S", 120.0)
    monkeypatch.setattr(sponsored_routes, "READ_TIMEOUT_S", 120.0)
    org_id = await _org_id(clients)
    teammates = [await _member(org_id, f"mate{n}@superdesign.dev") for n in range(3)]
    async with admin_session_maker() as holder:
        await holder.execute(text("SELECT id FROM org WHERE id = :id FOR NO KEY UPDATE"), {"id": org_id})
        assert (await free.get(f"/call/{EP}", params=QUERY)).status_code == 200
        await asyncio.wait_for(mark_sent.wait(), 60)   # and it cannot end before `holder` does
        assert mark_sent.lent_by is _background_engine.sync_engine
        for token in teammates:   # each a caller the service must read first
            r = await free.get(f"/call/{EP}", params=QUERY, headers={"X-Treg-Token": token})
            assert r.status_code == 200, r.text
        assert len(first_free_call._writing) == 1, "still waiting"
        await holder.rollback()
    assert (await _org(clients)).first_free_call_at is not None


async def test_a_routed_call_cut_off_after_its_answer_is_not_counted(monkeypatch):
    """Its deadline fires while the answered call is still finishing: the caller gets a 504."""
    noted = []
    monkeypatch.setattr(first_free_call, "note", noted.append)
    context = SimpleNamespace(sponsorship=None, marketplace=None,
                              input=SimpleNamespace(caller="team", sponsored=SimpleNamespace(route=None)))
    response = SimpleNamespace(status=200, raw_headers=((b"X-Treg-Route-Outcome", b"hit"),))

    async def cut_short():
        try:
            await asyncio.Event().wait()
        finally:
            await sponsored_call.finish(context, response)
    task = asyncio.create_task(cut_short())
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert noted == []
    await sponsored_call.finish(context, response)
    assert noted == ["team"]
