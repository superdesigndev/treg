"""Village.ai on treg's key: a Village app key with no person behind it. It serves the global data
rows, bills what Village reports, and never serves the rows that answer from one person's network."""
import httpx
import pytest
from httpx import AsyncClient

from treg import api as A
from treg.config import get_settings
from treg.domain import money
from treg.domain.catalog import store as catalog_store
from test_marketplace_call import _balance, _dropleads_response

CREDIT = 20_000   # one Village credit in micro-USD (fx.yaml)
PERSON = {"linkedin_url": "https://www.linkedin.com/in/satyanadella"}
PAIR = {"person_a_linkedin_url": PERSON["linkedin_url"], "person_b_linkedin_url": PERSON["linkedin_url"]}
OWN_NETWORK = {
    "village.people.intro_paths", "village.companies.intro_paths", "village.companies.intro_paths.check",
    "village.people.connection_rank", "village.companies.connection_rank", "village.account.identity",
}


@pytest.fixture
def village_on(monkeypatch):
    monkeypatch.setenv("TREG_PLATFORM_KEY_VILLAGE", "sk_PLATFORM-VILLAGE")
    monkeypatch.setenv("TREG_PLATFORM_PROVIDERS", "village")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


async def _call(clients, monkeypatch, endpoint, body, answer, seen=None):
    def upstream(request):
        if seen is not None:
            seen.append(request)
        return _dropleads_response(*answer)

    async with AsyncClient(transport=httpx.MockTransport(upstream)) as vendor:
        monkeypatch.setattr(A.app.state, "http", vendor)
        return await clients.post(f"/call/{endpoint}", json=body)


def test_only_the_network_and_account_rows_stay_off_tregs_key():
    cat = catalog_store.load()
    rows = {i: ep for i, ep in cat.by_id.items() if ep["provider"] == "village"}
    assert {i for i, ep in rows.items() if not cat.platform_eligible(ep)} == OWN_NETWORK
    # A connected key answers search and email from its owner's own network, so nothing is shared.
    assert {ep["cache"] for ep in rows.values()} == {"forbidden"}


@pytest.mark.parametrize("endpoint,body,metadata,data,credits", [
    ("village.people.search", {"prompt": "CEO of Microsoft", "limit": 3}, {"credits_used": 1}, [{}] * 3, 1),
    ("village.people.search", {"prompt": "CEO of Microsoft", "scope": "global"}, {"credits_used": 5}, [{}] * 25, 5),
    ("village.people.search", {"prompt": "nobody"}, {}, [], 0),   # Village leaves credits_used out at 0
    ("village.companies.search", {"prompt": "Stripe", "limit": 1}, {"credits_used": 1}, [{}], 1),
    ("village.companies.employees", {"company_domain": "stripe.com", "limit": 7}, {"credits_used": 2}, [{}] * 7, 2),
    ("village.people.alumni", {"school": "MIT", "company_domain": "google.com"}, {}, [], 0),
    ("village.people.overlap", PAIR, {"credits_used": 1}, {"overlapped": True}, 1),
    ("village.people.overlap", PAIR, {}, {"overlapped": False}, 0),
    ("village.people.email.find", PERSON, {"credits_used": 1}, {"email": "a@example.com"}, 1),
    ("village.people.email.find", PERSON, {}, {"email": None, "emails": []}, 0),
    ("village.people.posts", PERSON, {"credits_used": 1}, [{}], 1),
    ("village.people.posts", {**PERSON, "cursor": "x"}, {}, [{}], 0),   # a page already fetched
    ("village.people.enrich", PERSON, {}, {"full_name": "A"}, 1),
    ("village.companies.enrich", {"domain": "stripe.com"}, {}, {"name": "A"}, 1),
    ("village.people.from_email", {"email": "a@example.com"}, {}, {"full_name": "A"}, 2),
    ("village.people.enrich.stored", {**PERSON, "mode": "cached_only"}, {}, {"full_name": "A"}, 0),
])
async def test_a_call_on_tregs_key_bills_what_village_charges(
    clients, village_on, monkeypatch, endpoint, body, metadata, data, credits,
):
    seen = []
    before = await _balance(clients)
    r = await _call(clients, monkeypatch, endpoint, body, (200, {"data": data, "metadata": metadata}), seen)
    assert r.status_code == 200, r.text
    assert seen[0].headers["authorization"] == "Bearer sk_PLATFORM-VILLAGE"
    assert before - await _balance(clients) == (money.with_margin(credits * CREDIT) if credits else 0)


@pytest.mark.parametrize("endpoint", ["village.people.enrich", "village.people.from_email", "village.people.posts"])
async def test_a_person_village_cannot_find_is_free(clients, village_on, monkeypatch, endpoint):
    before = await _balance(clients)
    body = {"email": "a@example.com"} if endpoint.endswith("from_email") else PERSON
    r = await _call(clients, monkeypatch, endpoint, body, (404, {"error": {"status": 404}}))
    assert r.status_code == 404
    assert await _balance(clients) == before


@pytest.mark.parametrize("endpoint,field,value", [
    ("village.people.search", "specific_list_data", {"people_linkedin_identifiers": ["a"]}),
    ("village.people.search", "list_filter", {"people_list_id": 1}),
    ("village.people.search", "network_filters", {"connection_degrees": [1]}),
    ("village.companies.search", "list_filter", {"company_list_id": 1}),
    ("village.companies.search", "network_filters", {"connection_degrees": [1]}),
])
async def test_search_refuses_what_needs_a_persons_network_or_lists(
    clients, village_on, monkeypatch, endpoint, field, value,
):
    seen = []
    before = await _balance(clients)
    r = await _call(clients, monkeypatch, endpoint, {"prompt": "x", field: value}, (200, {"data": []}), seen)
    assert r.status_code == 400, r.text
    assert r.json()["detail"]["parameter"] == f"body.{field}"
    assert not seen
    assert await _balance(clients) == before
