import httpx
import pytest

from treg.api import app
from treg.config import get_settings
from treg.domain.catalog import store


@pytest.fixture
def bloomberry(clients, monkeypatch):
    monkeypatch.setenv("TREG_PLATFORM_PROVIDERS", "bloomberry")
    monkeypatch.setenv("TREG_PLATFORM_KEY_BLOOMBERRY", "shared")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def test_bloomberry_platform_eligibility():
    catalog = store.load()
    tools = [ep for ep in catalog.by_id.values() if ep["provider"] == "bloomberry"]
    assert tools and all(catalog.platform_eligible(ep) for ep in tools)


async def test_free_count_cannot_request_paid_rows(clients, bloomberry, monkeypatch):
    calls = []

    def upstream(request):
        calls.append(request)
        return httpx.Response(200, stream=httpx.ByteStream(b'{"users": [], "pagination": {"total_items": 12}}'))

    url = "/call/bloomberry.companies.search.count?vendor_name=CRM"
    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:
        monkeypatch.setattr(app.state, "http", client)
        for suffix in ("", "&limit=1", "&limit=0&limit=1", "&limit=0&api_key=other"):
            response = await clients.get(url + suffix)
            assert response.status_code == 400, response.text
        assert not calls
        response = await clients.get(url + "&limit=0")
        assert response.status_code == 200, response.text
        assert response.headers.get("X-Treg-Cost-Micro", "0") == "0"
        assert len(calls) == 1 and calls[0].url.params.get_list("limit") == ["0"]


async def test_company_rows_settle_on_shared_key_only(clients, bloomberry, monkeypatch):
    keys = []

    def upstream(request):
        keys.append(request.headers["authorization"])
        if request.url.path == "/vendors/trend.json":
            return httpx.Response(200, stream=httpx.ByteStream(b'{"facets": {}}'))
        return httpx.Response(200, stream=httpx.ByteStream(b'{"users": [{"domain": "example.org"}]}'))

    url = "/call/bloomberry.companies.tech_stack.users?vendor_name=CRM&limit=2"
    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:
        monkeypatch.setattr(app.state, "http", client)
        response = await clients.get(url)
        assert response.status_code == 200, response.text
        assert response.headers["X-Treg-Cost-Micro"] == "60000"
        connected = await clients.post("/connections/token", json={"provider": "bloomberry", "token": "own-key"})
        assert connected.status_code == 200, connected.text
        response = await clients.get(url)
        assert response.status_code == 200, response.text
        assert response.headers.get("X-Treg-Cost-Micro", "0") == "0"
        assert keys == ["Bearer shared", "Bearer own-key", "Bearer own-key"]
