"""`TREG_REPORTED_CHARGE_LIST_SHARE`: what a provider's reported charge bills on treg's key."""
from __future__ import annotations

import json

import pytest
from pydantic import ValidationError
from sqlmodel import select
from test_asynctasks import _response
from test_dataforseo_async import GET, POST, TASK_A, _envelope, _task, dfs_platform  # noqa: F401

from treg import audit
from treg.application.call import service as call_service
from treg.config import Settings, get_settings
from treg.infra.db import session_maker
from treg.models import AsyncTaskRecord, CallRecord

VOLUME = "dataforseo.google.keywords.volume"
OTHER = "dataforseo.google.serp.organic"


@pytest.fixture
def share(monkeypatch, dfs_platform):
    def set_(value: dict) -> None:
        monkeypatch.setenv("TREG_REPORTED_CHARGE_LIST_SHARE", json.dumps(value))
        get_settings.cache_clear()
    return set_


def _relays(monkeypatch, *answers):
    queue = [_response(200, answer) for answer in answers]

    async def relay(*args, **kwargs):
        return queue.pop(0)

    monkeypatch.setattr(call_service, "relay", relay)


def _answer(cost: float) -> dict:
    return _envelope([_task(TASK_A, 20000, cost, result=[{"keyword": "tea", "cost": 7}])])


@pytest.mark.parametrize("shares,endpoint,cost,charged", [
    ({}, VOLUME, 0.06, 60_000),
    ({"dataforseo": 0.8}, VOLUME, 0.06, 75_000),
    ({"dataforseo": 0.8}, VOLUME, 0.019229, 24_036),
    ({"dataforseo": 0.8}, VOLUME, 0, 0),
    ({"dataforseo": 0.8, VOLUME: 1}, VOLUME, 0.06, 60_000),
    ({"dataforseo": 0.8, VOLUME: 1}, OTHER, 0.002, 2_500),
    ({"moz": 0.8}, VOLUME, 0.06, 60_000),
])
async def test_a_reported_charge_bills_its_list_price_and_is_recorded_as_reported(
        clients, monkeypatch, share, shares, endpoint, cost, charged):
    share(shares)
    _relays(monkeypatch, _answer(cost))
    answer = await clients.post(f"/call/{endpoint}", json=[{"keyword": "tea", "keywords": ["tea"]}])
    assert answer.status_code == 200, answer.text
    assert answer.headers["X-Treg-Cost-Micro"] == str(charged)
    await audit.drain()
    async with session_maker() as db:
        row = (await db.execute(select(CallRecord))).scalars().one()
    assert (row.cost_charged_micro, row.cost_observed_micro) == (charged, round(cost * 1_000_000))
    shown = next(c for c in (await clients.get("/calls")).json() if c["id"] == row.id)
    assert (shown["cost_charged_micro"], shown["cost_observed_micro"]) == (charged, None)


@pytest.mark.parametrize("own", [False, True])
async def test_the_reported_charge_is_shown_only_on_a_teams_own_key(clients, monkeypatch, share, own):
    share({"dataforseo": 0.8})
    if own:
        await clients.post("/secrets", json={"name": "dataforseo", "value": "own:key"})
    _relays(monkeypatch, _answer(0.06))
    answer = await clients.post(f"/call/{VOLUME}", json=[{"keywords": ["tea"]}],
                                headers={"X-Treg-Keep-Reported-Charge": "true"})
    expected = _answer(0.06)
    if not own:
        del expected["cost"], expected["tasks"][0]["cost"]
    assert answer.json() == expected
    assert ("X-Treg-Cost-Micro" in answer.headers) is not own


async def test_a_task_settles_at_the_share_it_was_posted_with_and_its_read_shows_no_cost(
        clients, monkeypatch, share):
    share({"dataforseo": 0.8})
    finished = _envelope([_task(TASK_A, 20000, 0.00375, result=[{"items": []}])])
    _relays(monkeypatch, _envelope([_task(TASK_A, 20100, 0.00375)]), finished)
    posted = await clients.post(f"/call/{POST}", json=[{"keyword": "tea"}])
    assert posted.status_code == 200 and '"cost"' not in posted.text
    share({"dataforseo": 0.5})
    read = await clients.get(f"/call/{GET}", params={"id": TASK_A})
    assert read.status_code == 200 and read.json()["tasks"][0]["result"] == [{"items": []}]
    assert '"cost"' not in read.text
    async with session_maker() as db:
        task = (await db.execute(select(AsyncTaskRecord))).scalar_one()
    assert (task.status, task.settled_micro) == ("settled", 4_688)
    stored = await clients.get(f"/calls/{posted.headers['X-Treg-Call-Id']}/result")
    assert stored.status_code == 200 and "0.00375" not in stored.text


@pytest.mark.parametrize("bad", [0, -0.5, 1.5, 70])
def test_a_share_outside_zero_to_one_is_refused(bad):
    with pytest.raises(ValidationError):
        Settings(reported_charge_list_share={"dataforseo": bad})
