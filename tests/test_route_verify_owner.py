"""`X-Treg-Route-Verify: owner`: a found number counts only when TrestleIQ says it is this person's.

Strict with the contract's `check_owner`. The check needs a name: the one the caller sent, or one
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
OWNER = {"X-Treg-Route-Verify": "owner"}
URL = {"linkedin_url": "https://www.linkedin.com/in/example"}
NAMED = {**URL, "full_name": "Jane Doe"}
PERSON = (200, {"person": {"name": "Jane Doe", "first_name": "Jane", "last_name": "Doe"}})


def _owner(match) -> tuple[int, dict]:
    return 200, {"phone": {"is_valid": True, "name_match": match, "contact_grade": "A", "line_type": "Mobile",
                           "activity_score": 90}}


@pytest.fixture
def owner_on(monkeypatch, platform_on):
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
    r = await clients.post(f"/call/{FIND}", json=body, headers={**OWNER, **headers})
    assert r.status_code == 200, r.text
    assert before - await _balance(clients) == int(r.headers["X-Treg-Cost-Micro"]) == r.json()["_treg"]["charged_micro"]
    async with session_maker() as db:
        assert (await db.execute(select(Hold))).scalars().all() == []
    return r, seen


async def test_another_persons_number_goes_on_to_the_next_provider(clients: AsyncClient, owner_on, monkeypatch):
    r, seen = await _ask(clients, monkeypatch, {"quickenrich": [_quickenrich("4155550142", "US")],
                                                "tomba": [_tomba("+14155550199")], "trestle": [_owner(False), _owner(True)]})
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


async def test_no_number_of_this_person_is_a_miss(clients: AsyncClient, owner_on, monkeypatch):
    r, _ = await _ask(clients, monkeypatch, {"quickenrich": [_quickenrich("4155550142", "US")],
                                             "tomba": [_tomba("+14155550142")], "trestle": [_owner(False)]},
                      **{"X-Treg-Route-Exclude": "dropleads"})   # it also finds phones
    d = r.json()
    assert d["_treg"]["outcome"] == "miss" and d["output"]["phone"] is None
    assert d["_treg"]["verification"]["verdict"] == "mismatch"


async def test_a_missing_name_is_looked_up_once(clients: AsyncClient, owner_on, monkeypatch):
    r, seen = await _ask(clients, monkeypatch, {
        "quickenrich": [_quickenrich("4155550142", "US")], "tomba": [_tomba("+14155550199")],
        "dropleads": [PERSON], "trestle": [_owner(False), _owner(True)]}, body=URL)
    assert seen == ["quickenrich", "dropleads", "trestle", "tomba", "trestle"]
    d = r.json()
    rejected, passed = d["_treg"]["tried"][0]["verification"], d["_treg"]["verification"]
    assert rejected["cost_micro"] > passed["cost_micro"], "the lookup is part of the first check's cost"
    call_id = r.headers["X-Treg-Call-Id"]
    async with session_maker() as db:
        settled = {e.call_id for e in (await db.execute(select(LedgerEntry))).scalars() if e.kind == "settle"}
    assert {f"{call_id}:n:r0", f"{call_id}:v", f"{call_id}:v2"} < settled


async def test_without_a_name_the_hit_stands_unchecked(clients: AsyncClient, owner_on, monkeypatch):
    down = (503, {"message": "down"})
    r, seen = await _ask(clients, monkeypatch, {"quickenrich": [_quickenrich("4155550142", "US")],
                                                "dropleads": [down] * 3, "tomba": [down] * 3}, body=URL)
    assert "trestle" not in seen
    d = r.json()
    assert d["output"]["phone"] == "+14155550142"
    assert d["_treg"]["verification"]["checked"] is False and d["_treg"]["verification"]["reason"] == "no_name"


async def test_a_number_outside_the_us_plan_is_not_checked(clients: AsyncClient, owner_on, monkeypatch):
    r, seen = await _ask(clients, monkeypatch, {"quickenrich": [_quickenrich("+447540822872", "GB")]}, body=URL)
    d = r.json()
    assert seen == ["quickenrich"] and d["output"]["phone"] == "+447540822872"
    assert d["_treg"]["verification"]["reason"] == "not_us_number"
    assert d["_treg"]["advice"] == catalog_store.load().contracts["people.phone.find"].check_owner.skip_advice


async def test_no_verdict_keeps_the_hit(clients: AsyncClient, owner_on, monkeypatch):
    r, _ = await _ask(clients, monkeypatch, {"quickenrich": [_quickenrich("4155550142", "US")], "trestle": [_owner(None)]})
    assert r.json()["output"]["phone"] == "+14155550142"
    assert r.json()["_treg"]["verification"]["reason"] == "checker_failed"


@pytest.mark.parametrize(("endpoint", "body", "extra"), [
    (FIND, NAMED, {"X-Treg-Route-Waterfall": "0"}), ("treg.people.email.find", {"full_name": "Jane Doe", "domain": "stripe.com"}, {}),
    ("treg.people.enrich", URL, {})])
async def test_owner_is_refused_unbilled_where_it_cannot_work(clients: AsyncClient, owner_on, monkeypatch, endpoint, body, extra):
    seen: list = []
    monkeypatch.setattr(call_service, "relay", _relay({}, seen))
    before = await _balance(clients)
    r = await clients.post(f"/call/{endpoint}", json=body, headers={**OWNER, **extra})
    assert r.status_code == 422 and r.json()["detail"]["error"] == "route_verify_unsupported"
    assert seen == [] and await _balance(clients) == before


def test_reject_words_and_the_name_endpoint_exist():
    cat = catalog_store.load()
    check = cat.contracts["people.phone.find"].check_owner
    assert set(check.reject) <= set(cat.contracts[cat.by_id[check.endpoint]["capability"]].verdict_words)
    assert cat.by_id[check.name_from]["kind"] == "routed" and "full_name" in cat.contracts["people.enrich"].output
