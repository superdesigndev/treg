"""Result classification and route guidance at the HTTP call boundary."""

from __future__ import annotations

import httpx
import pytest

from treg.application.call import service
from treg.application.call.types import CallFailure
from treg.config import get_settings
from treg.domain.catalog import store
from treg.infra.db import session_maker
from treg.models import IdempotentCall
from treg.application.call import run as call

from test_marketplace_call import EP, _fake_relay, _seed_answer, platform_on  # noqa: F401

RESULT = "X-Treg-Result-State"
ROUTED = "X-Treg-Routed-Tool"
EMAIL_ROUTE = "treg.people.email.find"
COMMENTS_ROUTE = "treg.tiktok.video.comments"


@pytest.fixture
def email_platform(monkeypatch):
    monkeypatch.setenv("TREG_PLATFORM_KEY_TOMBA", "TEST-TOMBA")
    monkeypatch.setenv("TREG_PLATFORM_KEY_TOMBA_SECRET", "TEST-TOMBA-SECRET")
    monkeypatch.setenv("TREG_PLATFORM_KEY_PROSPEO", "TEST-PROSPEO")
    monkeypatch.setenv("TREG_PLATFORM_PROVIDERS", "tomba,prospeo")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def _upstream(status, body, *headers):
    original = _fake_relay(status, body)

    async def relay(*args, **kwargs):
        response = await original(*args, **kwargs)
        response.raw_headers = ((b"content-type", b"application/json"), *headers)
        return response

    return relay


@pytest.mark.parametrize(("status", "body", "empty", "alternative"), [
    (400, b'{"error":true,"error_code":"NO_MATCH"}', "empty", EMAIL_ROUTE),
    (400, b'{"error":true,"error_code":"INVALID_DATAPOINTS"}', None, None),
    (429, b'{"error":"busy"}', None, EMAIL_ROUTE),
    (502, b'{"error":"unavailable"}', None, EMAIL_ROUTE),
])
async def test_relay_distinguishes_a_declared_miss_from_a_request_error_and_outage(
    clients, monkeypatch, email_platform, status, body, empty, alternative,
):
    monkeypatch.setattr(service, "relay", _upstream(
        status, body, (b"x-treg-result-state", b"forged"), (b"x-treg-routed-tool", b"forged"),
    ))
    response = await clients.post("/call/prospeo.people.email.find", json={
        "enrich_mobile": False, "only_verified_email": True, "only_verified_mobile": False,
        "data": {"first_name": "Example", "last_name": "Person", "company_website": "example.com"},
    })
    assert response.status_code == status, response.text
    assert response.content == body
    assert response.headers.get_list(RESULT) == ([empty] if empty else [])
    assert response.headers.get_list(ROUTED) == ([alternative] if alternative else [])
    assert "X-Treg-Error" not in response.headers


@pytest.mark.parametrize(("document", "empty"), [
    (b'{"data":{"email":null}}', "empty"),
    (b'{"error":"a page failed","data":{"email":null}}', "empty"),
    (b'{"error":"a page failed","data":{"email":"person@example.com"}}', None),
])
async def test_metered_2xx_miss_requires_an_empty_result_even_with_a_provider_error(
    clients, monkeypatch, email_platform, document, empty,
):
    monkeypatch.setattr(service, "relay", _upstream(200, document, (b"x-treg-result-state", b"forged")))
    response = await clients.get("/call/tomba.people.email.find", params={
        "full_name": "Example Person", "domain": "example.com",
    })
    assert response.status_code == 200, response.text
    assert response.content == document
    assert response.headers.get(RESULT) == empty
    assert response.headers[ROUTED] == EMAIL_ROUTE


async def test_unmetered_response_cannot_spoof_result_state(clients, monkeypatch, email_platform):
    secret = await clients.post("/secrets", json={"name": "prospeo", "value": "TEST-OWN-KEY"})
    assert secret.status_code == 201 or secret.status_code == 200, secret.text
    body = b'{"error":true,"error_code":"NO_MATCH"}'
    monkeypatch.setattr(service, "relay", _upstream(400, body, (b"x-treg-result-state", b"empty"),
                                                   (b"x-treg-routed-tool", b"forged")))
    response = await clients.post("/call/prospeo.people.email.find", json={
        "enrich_mobile": False, "only_verified_email": True, "only_verified_mobile": False,
        "data": {"first_name": "Example", "last_name": "Person", "company_website": "example.com"},
    })
    assert response.status_code == 400 and response.content == body
    assert "X-Treg-Cost-Micro" not in response.headers
    assert RESULT not in response.headers and ROUTED not in response.headers


@pytest.mark.parametrize(("target", "status", "body", "treg_error"), [
    (EP, 410, b'{"detail":{"error":"idempotency_outcome_unknown"}}', True),
    (COMMENTS_ROUTE, 409, b'{"detail":"stored error"}', True),
    (EP, 409, b'{"error":"provider_conflict"}', False),
])
async def test_error_replay_keeps_the_treg_error_marker(clients, target, status, body, treg_error):
    key = f"error-replay-{target}-{status}"
    row_id = await _seed_answer(clients, key, body=body)
    async with session_maker() as db:
        row = await db.get(IdempotentCall, row_id)
        row.response_status = status
        await db.commit()

    response = await clients.get(f"/call/{target}", headers={"Idempotency-Key": key})
    assert response.status_code == status and response.content == body
    assert response.headers["X-Treg-Idempotent-Replay"] == "true"
    assert (response.headers.get("X-Treg-Error") == "1") is treg_error
    assert RESULT not in response.headers and ROUTED not in response.headers


@pytest.mark.parametrize(("status", "enabled", "visible"), [
    (200, True, True), (429, True, True), (503, True, True),
    (200, False, False), (429, False, False),
])
async def test_relay_only_sends_its_own_route_when_discovery_is_on(
    clients, monkeypatch, platform_on, status, enabled, visible,
):
    monkeypatch.setattr(store, "routed_discovery_on", lambda: enabled)
    monkeypatch.setattr(service, "relay", _upstream(
        status, b'{"data":{"comments":[{"id":"1"}]}}', (b"x-treg-routed-tool", b"forged"),
    ))
    response = await clients.get(f"/call/{EP}?aweme_id=7")
    assert response.status_code == status, response.text
    assert response.headers.get_list(ROUTED) == ([COMMENTS_ROUTE] if visible else [])


@pytest.mark.parametrize(("kind", "status", "error", "allowed"), [
    ("share_busy", 429, None, True),
    ("provider_rate_limited", 429, None, True),
    ("provider_capacity", 503, "provider_capacity_unavailable", True),
    ("provider_paused", 503, None, False),
    ("upstream_busy", 503, None, True),
    ("connect_failed", 502, None, True),
    ("read_timeout", 502, None, True),
    ("platform_account_retired", 410, None, True),
    ("platform_account_split", 409, None, True),
    ("platform_account_unavailable", 503, None, True),
    ("platform_key_missing", 503, None, False),
    ("stream_interrupted", 502, None, False),
    ("response_buffer_limit", 502, None, False),
    ("insufficient_balance", 402, None, False),
    ("route_max_cost", 402, None, False),
    ("capability_pinned", 403, None, False),
    ("admission_denied", 403, "funds_required", False),
    ("admission_denied", 403, "own_key_required", False),
    ("org_concurrency_limit", 429, None, False),
    ("org_rate_limit", 429, None, False),
    ("team_backpressure", 429, None, False),
    ("member_spend_cap_reached", 429, None, False),
    ("catalog_parameter_invalid", 422, None, False),
])
async def test_only_provider_availability_failures_get_a_route_before_marketplace_resolution(
    clients, monkeypatch, kind, status, error, allowed,
):
    async def fail(context, _client):
        assert context.marketplace is None
        context.endpoint_id = EP
        raise CallFailure(kind, status_code=status, detail={"error": error or kind}, retry_after_s=3)

    monkeypatch.setattr(call, "execute_call", fail)
    response = await clients.get(f"/call/{EP}?aweme_id=7")
    assert response.status_code == status, response.text
    assert response.json()["detail"]["error"] == (error or kind)
    assert response.headers["Retry-After"] == "3"
    assert response.headers["X-Treg-Error"] == "1"
    assert response.headers.get(ROUTED) == (COMMENTS_ROUTE if allowed else None)


async def test_disabling_discovery_hides_guidance_on_a_real_connect_failure(clients, monkeypatch, platform_on):
    monkeypatch.setattr(store, "routed_discovery_on", lambda: False)
    monkeypatch.setattr(service, "relay", _fake_relay(502, raises=httpx.ConnectError("unavailable")))
    response = await clients.get(f"/call/{EP}?aweme_id=7")
    assert response.status_code == 502
    assert response.headers["X-Treg-Error"] == "1"
    assert ROUTED not in response.headers
