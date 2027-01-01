"""MoltSets: an own key is never metered, and the capacity probe reads enrichment records."""
import json
from pathlib import Path

import httpx
import pytest
import yaml

from treg.config import get_settings
from treg.domain.capacity import collectors
from treg.domain.catalog.routing.contracts import parse_adapters
from test_marketplace_call import _balance, _entries, platform_on  # noqa: F401 - pytest fixtures

CATALOG = Path(__file__).parents[1] / "src/treg/catalog"


@pytest.fixture
def moltsets_on(monkeypatch, platform_on):
    monkeypatch.setenv("TREG_PLATFORM_KEY_MOLTSETS", "PLATFORM-MOLTSETS")
    monkeypatch.setenv("TREG_PLATFORM_PROVIDERS", "moltsets")
    get_settings.cache_clear()


async def test_byok_can_call_blocked_search_tools_without_treg_meter(clients, moltsets_on):
    await clients.post("/secrets", json={"name": "moltsets", "value": "OWN-MOLTSETS"})
    before = await _balance(clients)
    bodies = {
        "people.search": {"query": "engineer", "limit": 2},
    }
    for endpoint, body in bodies.items():
        response = await clients.post(
            "/call/moltsets." + endpoint, json=body, headers={"User-Agent": ""}
        )
        assert response.status_code == 200, response.text
        echoed = response.json()
        assert echoed["auth"] == "Bearer OWN-MOLTSETS"
        assert echoed["headers"]["user-agent"] == "treg/1.0 (+https://treg.to)"
        assert json.loads(echoed["body"]) == body
    assert await _balance(clients) == before
    assert not [e for e in await _entries(clients) if e["kind"] in ("reserve", "settle", "release")]


@pytest.mark.parametrize("five_hour,weekly,token_balance,expected", [
    (997, 4997, -1, 997),
    (None, None, -1, None),
])
async def test_capacity_probe_and_policy(five_hour, weekly, token_balance, expected):
    account = {
        "status": "active", "plan": "subscription_27", "token_balance": token_balance,
        "fair_use": {
            "enrich": {"records": {"5h": {"remaining": five_hour}, "1w": {"remaining": weekly}},
                       "requests": {"5h": {"remaining": 4999}}},
            "search": {"records": {"5h": {"remaining": 499}, "1w": {"remaining": 2499}},
                       "requests": {"5h": {"remaining": 2499}}},
        },
    }
    def probe(request):
        assert request.method == "POST" and json.loads(request.content) == {}
        assert request.headers["authorization"] == "Bearer test"
        assert request.headers["user-agent"] == "treg/1.0 (+https://treg.to)"
        return httpx.Response(200, json={"results": account, "status": "ok"})
    async with httpx.AsyncClient(transport=httpx.MockTransport(probe)) as client:
        row = await collectors._moltsets(client, "test")
    assert row["value"] == expected and row["unit"] == "enrichment records"
    assert "search records 499/5h" in row["note"]
    assert "never substituted for enrichment capacity" in row["note"]


def test_only_an_answer_about_where_the_person_lives_gives_a_location():
    """By email the country follows the company; by profile the city, state and country are the person's."""
    adapters = parse_adapters(yaml.safe_load((CATALOG / "adapters.yaml").read_text()))
    example = json.loads((CATALOG / "examples" / "moltsets.people.enrich.email.json").read_text())
    assert example["results"]["country"]
    person = adapters["moltsets.people.enrich.email"].from_upstream(example)
    assert person["full_name"] and person["title"] and person["company"] and person["linkedin_url"]
    assert not person.get("location")
    place = {"results": {"city": "Lyon", "state": None, "country": "France"}}
    assert "France" in adapters["moltsets.people.enrich.linkedin"].from_upstream(place)["location"]
