"""`X-Treg-Route-Verify: name`: a found number counts only when TrestleIQ has this person's name on it.

Strict with the contract's `check_name`. The check needs a name: the one the caller sent, or one
`treg.people.enrich` finds once, whose cost is part of the first check's."""

from __future__ import annotations

import json

import pytest
from httpx import AsyncClient
from sqlmodel import select

from treg.application.call import service as call_service
from treg.application.call.types import UpstreamResponse
from treg.config import get_settings
from treg.domain.catalog import store as catalog_store
from treg.infra.db import session_maker
from treg.models import Hold, LedgerEntry

from test_marketplace_call import _balance, platform_on  # noqa: F401
from test_route_verify_phone import FIND, _quickenrich, _tomba

TRESTLE = "trestleiq.people.contact.verify"
NAME = {"X-Treg-Route-Verify": "name"}
URL = {"linkedin_url": "https://www.linkedin.com/in/example"}
NAMED = {**URL, "full_name": "Jane Doe"}
PERSON = (200, {"person": {"name": "Jane Doe", "first_name": "Jane", "last_name": "Doe"}})


def _trestle(match) -> tuple[int, dict]:
    return 200, {"phone": {"is_valid": True, "name_match": match, "contact_grade": "A", "line_type": "Mobile",
                           "activity_score": 90}}


@pytest.fixture
def name_on(monkeypatch, platform_on):
    for name in ("QUICKENRICH", "TOMBA", "TOMBA_SECRET", "TRESTLEIQ", "DROPLEADS"):
        monkeypatch.setenv(f"TREG_PLATFORM_KEY_{name}", f"PLATFORM-{name}-KEY")
    monkeypatch.setenv("TREG_PLATFORM_PROVIDERS", "quickenrich,tomba,trestleiq,dropleads")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def _relay(answers, seen):
    async def relay(request, upstream_url, tool, secrets, client, **kwargs):
        provider = next(p for p in ("quickenrich", "trestle", "dropleads", "tomba") if p in upstream_url)
        seen.append(provider)
        async for _ in request.body_stream():
            pass
        status, doc = answers[provider].pop(0)

        async def stream():
            yield json.dumps(doc).encode()

        async def close():
            return None
        return UpstreamResponse(status, ((b"content-type", b"application/json"),), stream(), close)
    return relay


async def _ask(clients, monkeypatch, answers, body=NAMED, **headers):
    """The answer and the providers asked, in order; every hold is closed and the balance fell by the stated cost."""
    seen: list = []
    monkeypatch.setattr(call_service, "relay", _relay(answers, seen))
    before = await _balance(clients)
    r = await clients.post(f"/call/{FIND}", json=body, headers={**NAME, **headers})
    assert r.status_code == 200, r.text
    assert before - await _balance(clients) == int(r.headers["X-Treg-Cost-Micro"]) == r.json()["_treg"]["charged_micro"]
    async with session_maker() as db:
        assert (await db.execute(select(Hold))).scalars().all() == []
    return r, seen


async def test_a_number_under_another_name_goes_on_to_the_next_provider(clients: AsyncClient, name_on, monkeypatch):
    r, seen = await _ask(clients, monkeypatch, {"quickenrich": [_quickenrich("4155550142", "US")],
                                                "tomba": [_tomba("+14155550199")], "trestle": [_trestle(False), _trestle(True)]})
    d = r.json()
    assert seen == ["quickenrich", "trestle", "tomba", "trestle"], "a name sent is never looked up"
    assert d["output"]["phone"] == "+14155550199" and d["_treg"]["outcome"] == "hit"
    first, second = d["_treg"]["tried"]
    assert first["outcome"] == "miss" and first["verification"]["verdict"] == "mismatch"
    v = d["_treg"]["verification"]
    assert v["verdict"] == "match" and v["checked"] is True and v["served_by"] == TRESTLE
    assert d["_treg"]["charged_micro"] == (first["charged_micro"] + second["charged_micro"]
                                           + first["verification"]["cost_micro"] + v["cost_micro"])
    assert "advice" not in d["_treg"]


async def test_no_number_of_this_person_is_a_miss(clients: AsyncClient, name_on, monkeypatch):
    r, _ = await _ask(clients, monkeypatch, {"quickenrich": [_quickenrich("4155550142", "US")],
                                             "tomba": [_tomba("+14155550142")], "trestle": [_trestle(False)]},
                      **{"X-Treg-Route-Exclude": "dropleads"})   # it also finds phones
    d = r.json()
    assert d["_treg"]["outcome"] == "miss" and d["output"]["phone"] is None
    assert d["_treg"]["verification"]["verdict"] == "mismatch"


async def test_a_missing_name_is_looked_up_once(clients: AsyncClient, name_on, monkeypatch):
    r, seen = await _ask(clients, monkeypatch, {
        "quickenrich": [_quickenrich("4155550142", "US")], "tomba": [_tomba("+14155550199")],
        "dropleads": [PERSON], "trestle": [_trestle(False), _trestle(True)]}, body=URL)
    assert seen == ["quickenrich", "dropleads", "trestle", "tomba", "trestle"]
    d = r.json()
    rejected, passed = d["_treg"]["tried"][0]["verification"], d["_treg"]["verification"]
    assert rejected["cost_micro"] > passed["cost_micro"], "the lookup is part of the first check's cost"
    call_id = r.headers["X-Treg-Call-Id"]
    async with session_maker() as db:
        settled = {e.call_id for e in (await db.execute(select(LedgerEntry))).scalars() if e.kind == "settle"}
    assert {f"{call_id}:n:r0", f"{call_id}:v", f"{call_id}:v2"} < settled


@pytest.mark.parametrize("name", ["Jon", "Jon S."])
async def test_a_first_name_alone_never_rejects_a_number(clients: AsyncClient, name_on, monkeypatch, name):
    r, seen = await _ask(clients, monkeypatch, {"quickenrich": [_quickenrich("4155550142", "US")],
                                                "dropleads": [(200, {"person": {"name": name}})]}, body=URL)
    assert seen == ["quickenrich", "dropleads"] and r.json()["output"]["phone"] == "+14155550142"
    v = r.json()["_treg"]["verification"]
    assert v["reason"] == "no_name" and v["cost_micro"] > 0, "the lookup is still paid for"


async def test_an_excluded_provider_is_not_asked_for_the_name(clients: AsyncClient, name_on, monkeypatch):
    missed = (200, {"data": {}})
    r, seen = await _ask(clients, monkeypatch, {"quickenrich": [_quickenrich("4155550142", "US")], "tomba": [missed] * 3},
                         body=URL, **{"X-Treg-Route-Exclude": "dropleads"})
    assert "dropleads" not in seen
    assert r.json()["_treg"]["verification"]["reason"] == "no_name"


async def test_no_name_is_bought_when_the_check_does_not_fit(clients: AsyncClient, name_on, monkeypatch):
    r, seen = await _ask(clients, monkeypatch, {"quickenrich": [_quickenrich("4155550142", "US")]},
                         body=URL, **{"X-Treg-Route-Max-Cost": "0.02"})
    assert seen == ["quickenrich"] and r.json()["output"]["phone"] == "+14155550142"
    assert r.json()["_treg"]["verification"] == {
        "verdict": "unknown", "checked": False, "served_by": None, "cost_micro": 0, "reason": "over_cost_limit"}


async def test_the_budget_kept_for_the_check_includes_the_margin(clients: AsyncClient, name_on, monkeypatch):
    monkeypatch.setenv("TREG_PLATFORM_MARGIN", "0.5")
    get_settings.cache_clear()
    r, seen = await _ask(clients, monkeypatch, {"quickenrich": [_quickenrich("4155550142", "US")]},
                         body=URL, **{"X-Treg-Route-Max-Cost": "0.05"})
    assert seen == ["quickenrich"] and r.json()["_treg"]["verification"]["reason"] == "over_cost_limit"


async def test_a_teams_own_checker_key_needs_no_budget(clients: AsyncClient, name_on):
    from treg.application.call import route as call_route
    from treg.models import Secret
    async with session_maker() as db:
        secret = Secret(org_id=1, owner="tim@superdesign.dev", name="trestleiq", value="x")
        db.add(secret)
        await db.commit()
    caller = type("C", (), {"org_id": 1})()
    assert await call_route._has_own_key("trestleiq", caller) is True
    assert await call_route._has_own_key("dropleads", caller) is False


async def test_without_a_name_the_hit_stands_unchecked(clients: AsyncClient, name_on, monkeypatch):
    down = (503, {"message": "down"})
    r, seen = await _ask(clients, monkeypatch, {"quickenrich": [_quickenrich("4155550142", "US")],
                                                "dropleads": [down] * 3, "tomba": [down] * 3}, body=URL)
    assert "trestle" not in seen
    d = r.json()
    assert d["output"]["phone"] == "+14155550142"
    assert d["_treg"]["verification"]["checked"] is False and d["_treg"]["verification"]["reason"] == "no_name"


async def test_a_number_outside_the_us_plan_is_not_checked(clients: AsyncClient, name_on, monkeypatch):
    r, seen = await _ask(clients, monkeypatch, {"quickenrich": [_quickenrich("+447540822872", "GB")]}, body=URL)
    d = r.json()
    assert seen == ["quickenrich"] and d["output"]["phone"] == "+447540822872"
    assert d["_treg"]["verification"]["reason"] == "not_us_number"
    assert d["_treg"]["advice"] == catalog_store.load().contracts["people.phone.find"].check_name.skip_advice


async def test_no_verdict_keeps_the_hit(clients: AsyncClient, name_on, monkeypatch):
    r, _ = await _ask(clients, monkeypatch, {"quickenrich": [_quickenrich("4155550142", "US")], "trestle": [_trestle(None)]})
    assert r.json()["output"]["phone"] == "+14155550142"
    assert r.json()["_treg"]["verification"]["reason"] == "checker_failed"


@pytest.mark.parametrize(("endpoint", "body", "extra"), [
    (FIND, NAMED, {"X-Treg-Route-Waterfall": "0"}), ("treg.people.email.find", {"full_name": "Jane Doe", "domain": "stripe.com"}, {}),
    ("treg.people.enrich", URL, {})])
async def test_name_is_refused_unbilled_where_it_cannot_work(clients: AsyncClient, name_on, monkeypatch, endpoint, body, extra):
    seen: list = []
    monkeypatch.setattr(call_service, "relay", _relay({}, seen))
    before = await _balance(clients)
    r = await clients.post(f"/call/{endpoint}", json=body, headers={**NAME, **extra})
    assert r.status_code == 422 and r.json()["detail"]["error"] == "route_verify_unsupported"
    assert seen == [] and await _balance(clients) == before


def test_reject_words_and_the_name_endpoint_exist():
    cat = catalog_store.load()
    check = cat.contracts["people.phone.find"].check_name
    assert set(check.reject) <= set(cat.contracts[cat.by_id[check.endpoint]["capability"]].verdict_words)
    assert cat.by_id[check.name_from]["kind"] == "routed" and "full_name" in cat.contracts["people.enrich"].output
