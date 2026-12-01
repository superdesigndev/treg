"""People suppression on the call path: a suppressed person is refused in the request and in the
answer, on every key, before any charge; everything else is untouched."""
from __future__ import annotations

import json

import httpx
import pytest
from httpx import AsyncClient

import treg.api as A
from treg.application.call import suppression as call_suppression
from treg.config import get_settings
from treg.domain import suppression as rules
from treg.infra.db import session_maker
from treg.models import PeopleSuppression
from test_marketplace_call import _balance, _dropleads_response

KEY = "test-suppression-key"
PHONE = "+1 555 555 0100"
EMAIL = "jane.doe@acme.com"


def _vendor_answer(numbers):
    return _dropleads_response(200, {"data": [{"phone_number": n} for n in numbers]})


@pytest.fixture
def forager(monkeypatch):
    monkeypatch.setenv("TREG_PLATFORM_KEY_FORAGER", "PLATFORM-FORAGER")
    monkeypatch.setenv("TREG_PLATFORM_KEY_FORAGER_ACCOUNT", "1234")
    monkeypatch.setenv("TREG_PLATFORM_PROVIDERS", "forager")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.fixture
def suppression_on(monkeypatch):
    monkeypatch.setenv("TREG_SUPPRESSION_ENABLED", "true")
    monkeypatch.setenv("TREG_SUPPRESSION_KEY", KEY)
    get_settings.cache_clear()
    call_suppression.reset()
    yield
    call_suppression.reset()
    get_settings.cache_clear()


async def _block(kind: str, value: str) -> None:
    normalized = rules.normalize(kind, value)
    async with session_maker() as db:
        db.add(PeopleSuppression(kind=kind, digest=rules.digest(KEY.encode(), kind, normalized),
                                 note="test"))
        await db.commit()
    call_suppression.reset()
    await call_suppression.warm()


async def _call(clients, monkeypatch, body, numbers):
    seen = []

    def upstream(request):
        seen.append(json.loads(request.content))
        return _vendor_answer(numbers)

    async with AsyncClient(transport=httpx.MockTransport(upstream)) as vendor:
        monkeypatch.setattr(A.app.state, "http", vendor)
        response = await clients.post("/call/forager.people.phone.find", json=body)
    return response, seen


async def test_answer_naming_a_suppressed_phone_is_refused_and_not_charged(
        clients, monkeypatch, forager, suppression_on):
    await _block("phone", PHONE)
    before = await _balance(clients)
    response, seen = await _call(clients, monkeypatch, {"person_id": 7}, ["+15555550100"])
    assert response.status_code == 451, response.text
    assert response.json()["detail"]["error"] == "opted_out"
    assert len(seen) == 1                       # the vendor answered; treg kept the answer back
    assert await _balance(clients) == before    # the hold was released in full


async def test_request_naming_a_suppressed_email_never_reaches_the_vendor(
        clients, monkeypatch, forager, suppression_on):
    await _block("email", EMAIL)
    before = await _balance(clients)
    response, seen = await _call(clients, monkeypatch,
                                 {"person_id": 7, "email": "Jane.Doe+work@ACME.com"}, [])
    assert response.status_code == 451, response.text
    assert seen == []
    assert await _balance(clients) == before


async def test_other_people_are_answered_as_before(clients, monkeypatch, forager, suppression_on):
    await _block("phone", PHONE)
    response, seen = await _call(clients, monkeypatch, {"person_id": 8}, ["+15555550199"])
    assert response.status_code == 200, response.text
    assert response.json() == {"data": [{"phone_number": "+15555550199"}]}
    assert len(seen) == 1


async def test_off_switch_leaves_every_call_alone(clients, monkeypatch, forager):
    response, _ = await _call(clients, monkeypatch, {"person_id": 7}, ["+15555550100"])
    assert response.status_code == 200, response.text


async def test_on_without_a_key_refuses_people_endpoints_only(clients, monkeypatch, forager):
    monkeypatch.setenv("TREG_SUPPRESSION_ENABLED", "true")
    get_settings.cache_clear()
    call_suppression.reset()
    await call_suppression.warm()
    before = await _balance(clients)
    response, seen = await _call(clients, monkeypatch, {"person_id": 7}, ["+15555550100"])
    assert response.status_code == 503, response.text
    assert response.json()["detail"]["error"] == "suppression_unavailable"
    assert seen == []
    assert await _balance(clients) == before


async def test_own_key_is_refused_too(clients, monkeypatch, suppression_on):
    await clients.post("/secrets", json={"name": "forager", "value": "OWN-FORAGER"})
    await _block("email", EMAIL)
    response, seen = await _call(clients, monkeypatch, {"person_id": 7, "email": EMAIL}, [])
    assert response.status_code == 451, response.text
    assert seen == []


async def test_refused_request_is_not_kept_as_error_evidence(
        clients, monkeypatch, forager, suppression_on):
    from sqlmodel import select

    from treg import audit
    from treg.models import CallRecord
    await _block("email", EMAIL)
    response, _ = await _call(clients, monkeypatch, {"person_id": 7, "email": EMAIL}, [])
    assert response.status_code == 451
    await audit.drain()
    async with session_maker() as db:
        row = (await db.execute(select(CallRecord).where(
            CallRecord.call_ref == response.headers["X-Treg-Call-Id"]))).scalar_one()
    assert row.refused_by == "opted_out"
    assert row.error_request is None
    assert "acme" not in (row.error_response or "")


async def test_routed_find_stops_at_the_first_refusal(clients, monkeypatch, suppression_on):
    from test_route_verify_phone import _relay, _tomba
    from treg.application.call import service as call_service
    monkeypatch.setenv("TREG_PLATFORM_KEY_TOMBA", "PLATFORM-TOMBA-KEY")
    monkeypatch.setenv("TREG_PLATFORM_KEY_TOMBA_SECRET", "PLATFORM-TOMBA-SECRET")
    monkeypatch.setenv("TREG_PLATFORM_KEY_QUICKENRICH", "PLATFORM-QUICKENRICH-KEY")
    monkeypatch.setenv("TREG_PLATFORM_PROVIDERS", "tomba,quickenrich")
    get_settings.cache_clear()
    await _block("phone", "+14155550142")
    seen = []
    monkeypatch.setattr(call_service, "relay", _relay(
        {"tomba": [_tomba("+14155550142")] * 3, "quickenrich": [], "hlrlookup": []}, seen))
    before = await _balance(clients)
    r = await clients.post("/call/treg.people.phone.find", json={"email": "patrick@stripe.com"})
    assert r.status_code == 451, r.text
    assert len(seen) == 1, "no second provider is asked about a suppressed person"
    assert await _balance(clients) == before


async def test_an_archived_answer_is_refused_once_its_person_opts_out(clients, monkeypatch, suppression_on):
    from test_cache_result_admission import EMPTY, FOUND, URL, _call as cached_call, cache_on  # noqa: F401
    from treg.domain.catalog import store as catalog_store
    assert rules.applies(catalog_store.load().by_id["hunter.companies.emails"])
    monkeypatch.setenv("TREG_PLATFORM_PROVIDERS", "hunter")
    monkeypatch.setenv("TREG_PLATFORM_KEY_HUNTER", "test-platform-key")
    get_settings.cache_clear()
    s = get_settings()
    monkeypatch.setattr(s, "archive_mode", "serve")
    monkeypatch.setattr(s, "archive_serve_endpoints", "hunter.companies.emails")
    monkeypatch.setattr(s, "archive_serve_percent", 100)
    await call_suppression.warm()
    first = await cached_call(clients, monkeypatch, FOUND)
    assert first.status_code == 200 and first.content == FOUND
    await _block("email", "hello@example.com")
    before = await _balance(clients)
    second = await cached_call(clients, monkeypatch, EMPTY)
    assert second.status_code == 451, second.text
    assert await _balance(clients) == before


async def test_a_literal_plus_in_the_query_is_still_matched(clients, monkeypatch, suppression_on):
    """Decoded, `jane.doe+work@acme.com` in a query reads `jane.doe work@acme.com`; a provider
    may still read the `+`, so the raw query is checked too."""
    await clients.post("/secrets", json={"name": "hunter", "value": "OWN-HUNTER"})
    await _block("email", EMAIL)
    seen = []

    def upstream(request):
        seen.append(str(request.url))
        return httpx.Response(200, json={})

    async with AsyncClient(transport=httpx.MockTransport(upstream)) as vendor:
        monkeypatch.setattr(A.app.state, "http", vendor)
        r = await clients.get("/call/hunter.people.email.verify?email=Jane.Doe+work@Acme.com")
    assert r.status_code == 451, r.text
    assert seen == []


class _Bytes(httpx.AsyncByteStream):
    def __init__(self, data: bytes):
        self.data = data

    async def __aiter__(self):
        yield self.data


async def test_a_compressed_answer_is_read_decoded(clients, monkeypatch, forager, suppression_on):
    import gzip
    await _block("phone", PHONE)
    packed = gzip.compress(json.dumps({"data": [{"phone_number": "+15555550100"}]}).encode())

    def upstream(request):
        return httpx.Response(200, headers={"content-type": "application/json",
                                            "content-encoding": "gzip"}, stream=_Bytes(packed))

    before = await _balance(clients)
    async with AsyncClient(transport=httpx.MockTransport(upstream)) as vendor:
        monkeypatch.setattr(A.app.state, "http", vendor)
        r = await clients.post("/call/forager.people.phone.find", json={"person_id": 7})
    assert r.status_code == 451, r.text
    assert await _balance(clients) == before


async def test_a_bare_linkedin_handle_in_the_request_is_matched(
        clients, monkeypatch, forager, suppression_on):
    await _block("linkedin", "https://www.linkedin.com/in/jane-doe")
    response, seen = await _call(clients, monkeypatch, {"linkedin_public_identifier": "Jane-Doe"}, [])
    assert response.status_code == 451, response.text
    assert seen == []


async def test_a_stored_replay_is_checked_like_a_live_answer(
        clients, monkeypatch, forager, suppression_on):
    key = {"Idempotency-Key": "replay-after-opt-out"}
    seen = []
    await call_suppression.warm()

    def upstream(request):
        seen.append(1)
        return _vendor_answer(["+15555550100"])

    async with AsyncClient(transport=httpx.MockTransport(upstream)) as vendor:
        monkeypatch.setattr(A.app.state, "http", vendor)
        first = await clients.post("/call/forager.people.phone.find", json={"person_id": 7}, headers=key)
        assert first.status_code == 200, first.text
        await _block("phone", PHONE)
        again = await clients.post("/call/forager.people.phone.find", json={"person_id": 7}, headers=key)
    assert again.status_code == 451, again.text
    assert len(seen) == 1


async def test_a_stored_result_is_withheld_once_its_person_opts_out(clients, monkeypatch, suppression_on):
    from treg import audit
    from test_cache_result_admission import FOUND, _call as cached_call
    monkeypatch.setenv("TREG_PLATFORM_PROVIDERS", "hunter")
    monkeypatch.setenv("TREG_PLATFORM_KEY_HUNTER", "test-platform-key")
    get_settings.cache_clear()
    s = get_settings()
    monkeypatch.setattr(s, "archive_mode", "serve")
    monkeypatch.setattr(s, "archive_serve_endpoints", "hunter.companies.emails")
    monkeypatch.setattr(s, "archive_serve_percent", 100)
    await call_suppression.warm()
    first = await cached_call(clients, monkeypatch, FOUND)
    assert first.status_code == 200
    await audit.drain()
    call_id = first.headers["X-Treg-Call-Id"]
    shown = (await clients.get(f"/calls/{call_id}/result")).json()
    assert "hello@example.com" in shown["response"]["body_text"]

    await _block("email", "hello@example.com")
    hidden = (await clients.get(f"/calls/{call_id}/result")).json()
    assert hidden["response"] is None and hidden["request"] is None
    assert hidden["note"].startswith("withheld: this person asked")
    assert "hello@example.com" not in json.dumps(hidden)


async def test_an_endpoint_specific_linkedin_field_is_matched(clients, monkeypatch, suppression_on):
    await clients.post("/secrets", json={"name": "coresignal", "value": "OWN-CORESIGNAL"})
    await _block("linkedin", "linkedin.com/in/jane-doe")
    seen = []

    def upstream(request):
        seen.append(str(request.url))
        return httpx.Response(200, json={})

    async with AsyncClient(transport=httpx.MockTransport(upstream)) as vendor:
        monkeypatch.setattr(A.app.state, "http", vendor)
        r = await clients.get("/call/coresignal.people.enrich?identifier=jane-doe")
    assert r.status_code == 451, r.text
    assert seen == []


async def test_a_replay_keeps_the_endpoint_s_linkedin_fields(clients, monkeypatch, suppression_on):
    await clients.post("/secrets", json={"name": "coresignal", "value": "OWN-CORESIGNAL"})
    await call_suppression.warm()
    key = {"Idempotency-Key": "coresignal-replay"}

    def upstream(request):
        return httpx.Response(200, headers={"content-type": "application/json"},
                              stream=_Bytes(b'{"id": 1, "full_name": "Jane Doe"}'))

    async with AsyncClient(transport=httpx.MockTransport(upstream)) as vendor:
        monkeypatch.setattr(A.app.state, "http", vendor)
        first = await clients.get("/call/coresignal.people.enrich?identifier=jane-doe", headers=key)
        assert first.status_code == 200, first.text
        await _block("linkedin", "linkedin.com/in/jane-doe")
        again = await clients.get("/call/coresignal.people.enrich?identifier=jane-doe", headers=key)
    assert again.status_code == 451, again.text


def test_stored_request_parts_keep_the_body_as_it_was():
    from treg.api import _stored_request_parts
    parts = _stored_request_parts({"url": "https://x.test/a?b=jane%2Bx%40acme.com",
                                   "body_text": '{"linkedin_public_identifier":"jane-doe"}'})
    assert '{"linkedin_public_identifier":"jane-doe"}' in parts
    assert any("jane+x@acme.com" in p for p in parts)
    key = KEY.encode()
    assert any(rules.blocked(p, key, {("linkedin", rules.digest(key, "linkedin", "jane-doe"))})
               for p in parts)


async def test_a_profile_in_a_vendor_path_is_matched(clients, monkeypatch, suppression_on):
    await clients.post("/secrets", json={"name": "coresignal", "value": "OWN-CORESIGNAL"})
    await _block("linkedin", "linkedin.com/in/jane-doe")
    seen = []

    def upstream(request):
        seen.append(str(request.url))
        return httpx.Response(200, headers={"content-type": "application/json"}, stream=_Bytes(b"{}"))

    async with AsyncClient(transport=httpx.MockTransport(upstream)) as vendor:
        monkeypatch.setattr(A.app.state, "http", vendor)
        r = await clients.get("/call/coresignal/employee_multi_source/collect/jane-doe")
    assert r.status_code == 451, r.text
    assert seen == []


async def test_a_compressed_replay_is_read_decoded(clients, monkeypatch, forager, suppression_on):
    import gzip
    await call_suppression.warm()
    packed = gzip.compress(json.dumps({"data": [{"phone_number": "+15555550100"}]}).encode())
    key = {"Idempotency-Key": "compressed-replay"}

    def upstream(request):
        return httpx.Response(200, headers={"content-type": "application/json",
                                            "content-encoding": "gzip"}, stream=_Bytes(packed))

    async with AsyncClient(transport=httpx.MockTransport(upstream)) as vendor:
        monkeypatch.setattr(A.app.state, "http", vendor)
        first = await clients.post("/call/forager.people.phone.find", json={"person_id": 7}, headers=key)
        assert first.status_code == 200, first.text
        await _block("phone", PHONE)
        again = await clients.post("/call/forager.people.phone.find", json={"person_id": 7}, headers=key)
    assert again.status_code == 451, again.text
