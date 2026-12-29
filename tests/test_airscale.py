"""Airscale: work email and mobile run on treg's key, personal email only on a team's own key, and
every request carries treg's User-Agent (Airscale's firewall refuses library defaults with a 403)."""
import json

import httpx
import pytest

from treg import oauth_providers
from treg.config import get_settings
from treg.domain.catalog import store
from treg.domain.capacity import collectors
from test_marketplace_call import _balance, _entries, platform_on  # noqa: F401 - pytest fixtures

UA = "treg/1.0 (+https://treg.to)"


def test_found_contacts_run_on_treg_key_and_personal_email_does_not():
    cat = store.load()
    rows = {e["id"]: e for e in cat.endpoints if e.get("provider") == "airscale"}
    assert set(rows) == {"airscale.people.email.find", "airscale.people.email.find.personal",
                         "airscale.people.phone.find"}
    assert cat.platform_eligible(rows["airscale.people.email.find"])
    assert cat.platform_eligible(rows["airscale.people.phone.find"])
    # A 502 can follow a debit there, and generic error settlement cannot reconcile it.
    assert not cat.platform_eligible(rows["airscale.people.email.find.personal"])


def test_treg_key_sends_treg_user_agent():
    bindings = oauth_providers.platform_bindings(oauth_providers.get("airscale"))
    assert {(b["name"], b["format"]) for b in bindings} == {
        ("Authorization", "Bearer {secret}"), ("User-Agent", UA)}


@pytest.fixture
def airscale_on(monkeypatch, platform_on):
    monkeypatch.setenv("TREG_PLATFORM_KEY_AIRSCALE", "PLATFORM-AIRSCALE")
    monkeypatch.setenv("TREG_PLATFORM_PROVIDERS", "airscale")
    get_settings.cache_clear()


async def test_own_key_call_replaces_a_library_user_agent_and_is_not_metered(clients, airscale_on):
    await clients.post("/secrets", json={"name": "airscale", "value": "OWN-AIRSCALE"})
    before = await _balance(clients)
    body = {"linkedin_profile_url": "https://www.linkedin.com/in/example-person-000000"}
    response = await clients.post("/call/airscale.people.phone.find", json=body,
                                  headers={"User-Agent": "Python-urllib/3.12"})
    assert response.status_code == 200, response.text
    echoed = response.json()
    assert echoed["auth"] == "Bearer OWN-AIRSCALE"
    assert echoed["headers"]["user-agent"] == UA
    assert json.loads(echoed["body"]) == body
    assert await _balance(clients) == before
    assert not [e for e in await _entries(clients) if e["kind"] in ("reserve", "settle", "release")]


async def test_capacity_reads_the_free_credits_route():
    def probe(request):
        assert request.method == "POST" and str(request.url) == "https://api.airscale.io/v1/credits"
        assert json.loads(request.content) == {}
        assert request.headers["authorization"] == "Bearer test-key"
        assert request.headers["user-agent"] == UA
        return httpx.Response(200, json={"status": "success", "response": {"credits": 3958}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(probe)) as client:
        row = await collectors._airscale(client, "test-key")
    assert row == {"value": 3958, "unit": "credits", "note": "plan credit balance"}


@pytest.mark.parametrize("payload", [
    {"status": "success", "response": {"credits": None}},
    {"status": "success", "response": {"credits": "3958"}},
    {"status": "success", "response": {"credits": -1}},
    {"status": "success"},
])
async def test_capacity_refuses_a_balance_it_cannot_trust(payload):
    async with httpx.AsyncClient(transport=httpx.MockTransport(
        lambda _request: httpx.Response(200, json=payload)
    )) as client:
        with pytest.raises(ValueError, match="valid credit balance"):
            await collectors._airscale(client, "test-key")
