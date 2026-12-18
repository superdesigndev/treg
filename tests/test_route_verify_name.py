"""`X-Treg-Route-Verify: name`: a found number counts only when TrestleIQ has this person's name on it.

Strict with the contract's `check_name`. The check needs a name: the one the caller sent, or one
`treg.people.enrich` finds once, whose cost is part of the first check's."""

from __future__ import annotations

import json

import pytest
from httpx import AsyncClient
from sqlmodel import select

from treg import crypto
from treg.application.call import service as call_service
from treg.application.call.types import UpstreamResponse
from treg.config import get_settings
from treg.domain.catalog import store as catalog_store
from treg.infra.db import session_maker
from treg.models import Hold, LedgerEntry, Secret, Tool

from test_call_events import _flushed, events_on  # noqa: F401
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


@pytest.mark.parametrize("ceiling", ["0.08", "1"])
async def test_a_rejected_national_number_stays_rejected_with_its_country_code(clients, name_on, monkeypatch, ceiling):
    r, seen = await _ask(clients, monkeypatch, {
        "quickenrich": [_quickenrich("(415) 555-0142", "FR")], "tomba": [_tomba("+14155550142")],
        "trestle": [_trestle(False), (503, {})]},
        **{"X-Treg-Route-Exclude": "dropleads", "X-Treg-Route-Max-Cost": ceiling})
    assert r.json()["_treg"]["outcome"] == "miss" and r.json()["output"]["phone"] is None
    assert r.json()["_treg"]["verification"]["verdict"] == "mismatch"
    assert seen == ["quickenrich", "trestle", "tomba"]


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


async def test_the_name_lookup_event_is_a_child_of_the_find(clients: AsyncClient, name_on, events_on, monkeypatch):
    r, _ = await _ask(clients, monkeypatch, {
        "quickenrich": [_quickenrich("4155550142", "US")], "dropleads": [PERSON], "trestle": [_trestle(True)]}, body=URL)
    call_id = r.headers["X-Treg-Call-Id"]
    events = {e["call_ref"]: e for e in await _flushed(events_on)}
    lookup, attempt = events[f"{call_id}:n"], events[f"{call_id}:n:r0"]
    assert lookup["endpoint_id"] == "treg.people.enrich" and lookup["credential_tier"] == "routed"
    assert lookup["parent_ref"] == call_id and lookup["step"] == "n"
    assert lookup.get("waterfall_position") is None
    assert attempt["parent_ref"] == f"{call_id}:n" and attempt["step"] == "r0"
    assert [ref for ref, e in events.items() if e.get("parent_ref") is None] == [call_id], "the caller made one call"


@pytest.mark.parametrize("person", [{"name": "Jon"}, {"name": "Jon S."}, {"first_name": "Mary Ann"}, {"last_name": "De La Cruz"},
                                    {"name": "mary  ann", "first_name": "Mary Ann"}])
async def test_a_first_name_alone_never_rejects_a_number(clients: AsyncClient, name_on, monkeypatch, person):
    r, seen = await _ask(clients, monkeypatch, {"quickenrich": [_quickenrich("4155550142", "US")],
                                                "dropleads": [(200, {"person": person})]}, body=URL)
    assert seen == ["quickenrich", "dropleads"] and r.json()["output"]["phone"] == "+14155550142"
    v = r.json()["_treg"]["verification"]
    assert v["reason"] == "no_name" and v["cost_micro"] > 0, "the lookup is still paid for"


@pytest.mark.parametrize("part", [{"first_name": "Mary Ann"}, {"last_name": "van Beek"},
                                  {"full_name": "mary ann", "first_name": "Mary Ann"}])
async def test_one_part_of_a_name_sent_is_not_the_whole_name(clients: AsyncClient, name_on, monkeypatch, part):
    down = [(503, {"message": "down"})] * 3
    r, seen = await _ask(clients, monkeypatch, {"quickenrich": [_quickenrich("4155550142", "US")],
                                                "dropleads": list(down), "tomba": list(down)}, body={**URL, **part})
    assert "trestle" not in seen and r.json()["output"]["phone"] == "+14155550142"
    assert r.json()["_treg"]["verification"]["reason"] == "no_name"
    r, seen = await _ask(clients, monkeypatch, {"quickenrich": [_quickenrich("4155550142", "US")], "dropleads": [PERSON],
                                                "tomba": [], "trestle": [_trestle(True)]}, body={**URL, **part},
                         **{"Cache-Control": "no-cache"})
    assert seen == ["quickenrich", "dropleads", "trestle"], "the lookup finds the whole name"


@pytest.mark.parametrize("parts", [{"first_name": "Mary Ann", "last_name": "Doe"}, {"full_name": "Mary Ann"}])
async def test_both_parts_or_a_full_name_sent_need_no_lookup(clients: AsyncClient, name_on, monkeypatch, parts):
    _, seen = await _ask(clients, monkeypatch, {"quickenrich": [_quickenrich("4155550142", "US")],
                                                "trestle": [_trestle(True)]}, body={**URL, **parts})
    assert seen == ["quickenrich", "trestle"]


async def test_an_excluded_provider_is_not_asked_for_the_name(clients: AsyncClient, name_on, monkeypatch):
    missed = (200, {"data": {}})
    r, seen = await _ask(clients, monkeypatch, {"quickenrich": [_quickenrich("4155550142", "US")], "tomba": [missed] * 3},
                         body=URL, **{"X-Treg-Route-Exclude": "dropleads"})
    assert "dropleads" not in seen
    assert r.json()["_treg"]["verification"]["reason"] == "no_name"


async def test_no_name_is_bought_when_the_check_does_not_fit(clients: AsyncClient, name_on, monkeypatch):
    seen = []
    monkeypatch.setattr(call_service, "relay", _relay({"quickenrich": [_quickenrich("4155550142", "US")]}, seen))
    r = await clients.post(f"/call/{FIND}", json=URL, headers={**NAME, "X-Treg-Route-Max-Cost": "0.02"})
    assert seen == [] and r.status_code == 402, r.text
    assert r.json()["detail"]["error"] == "route_max_cost"


async def test_the_budget_kept_for_the_check_includes_the_margin(clients: AsyncClient, name_on, monkeypatch):
    monkeypatch.setenv("TREG_PLATFORM_MARGIN", "0.5")
    get_settings.cache_clear()
    seen = []
    monkeypatch.setattr(call_service, "relay", _relay({"quickenrich": [_quickenrich("4155550142", "US")]}, seen))
    r = await clients.post(f"/call/{FIND}", json=URL, headers={**NAME, "X-Treg-Route-Max-Cost": "0.05"})
    assert seen == [] and r.status_code == 402, r.text


async def _own(row):
    async with session_maker() as db:
        db.add(row)
        await db.commit()


async def test_a_teams_own_checker_key_needs_no_budget(clients: AsyncClient, name_on, monkeypatch):
    await _own(Secret(org_id=1, owner="tim@superdesign.dev", name="trestleiq", value=crypto.encrypt("x")))
    _, seen = await _ask(clients, monkeypatch, {"quickenrich": [_quickenrich("4155550142", "US")],
                                                "dropleads": [PERSON], "trestle": [_trestle(True)]},
                         body=URL, **{"X-Treg-Route-Max-Cost": "0.02"})
    assert seen == ["quickenrich", "dropleads", "trestle"]


async def test_a_team_tool_for_another_trestle_path_is_not_the_checkers_key(clients: AsyncClient, name_on, monkeypatch):
    await _own(Tool(org_id=1, owner="tim@superdesign.dev", name="trestle-address", host="api.trestleiq.com",
                    base_url="https://api.trestleiq.com/3.1/location", bindings=[]))
    seen = []
    monkeypatch.setattr(call_service, "relay", _relay({"quickenrich": [_quickenrich("4155550142", "US")]}, seen))
    r = await clients.post(f"/call/{FIND}", json=URL, headers={**NAME, "X-Treg-Route-Max-Cost": "0.02"})
    assert seen == [] and r.status_code == 402, r.text


async def test_no_name_is_bought_when_no_key_can_check(clients: AsyncClient, name_on, monkeypatch):
    monkeypatch.setenv("TREG_PLATFORM_PROVIDERS", "quickenrich,tomba,dropleads")
    get_settings.cache_clear()
    r, seen = await _ask(clients, monkeypatch, {"quickenrich": [_quickenrich("4155550142", "US")]}, body=URL)
    v = r.json()["_treg"]["verification"]
    assert seen == ["quickenrich"] and v["reason"] == "no_checker" and v["cost_micro"] == 0


@pytest.mark.parametrize("body", [NAMED, URL])
@pytest.mark.parametrize("spelling", ["trestleiq", "Tomba, TrestleIQ"])
async def test_an_excluded_checker_is_not_asked(clients: AsyncClient, name_on, monkeypatch, body, spelling):
    r, seen = await _ask(clients, monkeypatch, {"quickenrich": [_quickenrich("4155550142", "US")]},
                         body=body, **{"X-Treg-Route-Exclude": spelling})
    v = r.json()["_treg"]["verification"]
    assert seen == ["quickenrich"] and r.json()["output"]["phone"] == "+14155550142"
    assert v["reason"] == "excluded" and v["cost_micro"] == 0


@pytest.mark.parametrize("body", [NAMED, URL])
async def test_an_excluded_checker_is_not_held_back_from_the_cost_ceiling(
    clients: AsyncClient, name_on, monkeypatch, body,
):
    r, seen = await _ask(clients, monkeypatch, {"quickenrich": [_quickenrich("4155550142", "US")]},
                         body=body, **{"X-Treg-Route-Exclude": "trestleiq", "X-Treg-Route-Max-Cost": "0.02"})
    v = r.json()["_treg"]["verification"]
    assert seen == ["quickenrich"] and r.json()["output"]["phone"] == "+14155550142"
    assert v["reason"] == "excluded" and v["cost_micro"] == 0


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


async def test_a_us_number_without_its_country_code_is_checked(clients: AsyncClient, name_on, monkeypatch):
    """The provider's country is the employer's: a bare 10-digit number on the US plan is still a +1 number."""
    r, seen = await _ask(clients, monkeypatch, {"quickenrich": [_quickenrich("(415) 555-0142", "FR")],
                                                "tomba": [_tomba("+14155550199")], "trestle": [_trestle(False), _trestle(True)]})
    d = r.json()
    assert seen == ["quickenrich", "trestle", "tomba", "trestle"]
    first, _ = d["_treg"]["tried"]
    assert first["outcome"] == "miss" and first["verification"]["verdict"] == "mismatch"
    assert d["output"]["phone"] == "+14155550199" and d["_treg"]["verification"]["verdict"] == "match"


@pytest.mark.parametrize("phone", ["07540822872", "1555550142"])
async def test_a_national_number_off_the_us_plan_is_not_checked(clients: AsyncClient, name_on, monkeypatch, phone):
    r, seen = await _ask(clients, monkeypatch, {"quickenrich": [_quickenrich(phone, "GB")]}, body=URL)
    assert seen == ["quickenrich"] and r.json()["_treg"]["verification"]["reason"] == "not_us_number"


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


@pytest.mark.parametrize("body, reason", [(NAMED, "checker_failed"), (URL, "no_checker")])
async def test_a_checker_with_no_key_is_not_held_back_from_the_cost_ceiling(
    clients: AsyncClient, name_on, monkeypatch, body, reason,
):
    monkeypatch.setenv("TREG_PLATFORM_PROVIDERS", "quickenrich,tomba,dropleads")
    get_settings.cache_clear()
    r, seen = await _ask(clients, monkeypatch, {"quickenrich": [_quickenrich("4155550142", "US")]},
                         body=body, **{"X-Treg-Route-Max-Cost": "0.02"})
    v = r.json()["_treg"]["verification"]
    assert seen == ["quickenrich"] and r.json()["output"]["phone"] == "+14155550142"
    assert v["reason"] == reason and v["checked"] is False and v["cost_micro"] == 0



async def test_a_name_looked_up_once_is_not_held_back_from_later_finders(clients: AsyncClient, name_on, monkeypatch):
    answers = {"quickenrich": [_quickenrich("4155550142", "US")], "tomba": [_tomba("+14155550199")],
               "dropleads": [PERSON], "trestle": [_trestle(False), _trestle(True)]}
    r, seen = await _ask(clients, monkeypatch, {k: list(v) for k, v in answers.items()}, body=URL)
    whole = r.json()["_treg"]["charged_micro"]
    assert seen == ["quickenrich", "dropleads", "trestle", "tomba", "trestle"]
    # A ceiling that covers the first attempt, its one name lookup and check, and the second finder and
    # its check still asks the second finder: the lookup is already paid and is not looked up again.
    r, seen = await _ask(clients, monkeypatch, {k: list(v) for k, v in answers.items()}, body=URL,
                         **{"X-Treg-Route-Max-Cost": f"{whole / 1_000_000:.6f}", "Cache-Control": "no-cache"})
    d = r.json()
    assert seen == ["quickenrich", "dropleads", "trestle", "tomba", "trestle"]
    assert d["_treg"]["outcome"] == "hit" and d["output"]["phone"] == "+14155550199"
    assert d["_treg"]["verification"]["verdict"] == "match" and d["_treg"]["charged_micro"] == whole
