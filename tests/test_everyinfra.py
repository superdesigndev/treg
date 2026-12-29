import gzip
import json

import httpx
import pytest
from sqlalchemy import select

from treg import audit
from treg.api import app
from treg.config import get_settings
from treg.domain.catalog import store
from treg.infra.db import session_maker
from treg.models import CallRecord

SEARCH = "/call/everyinfra.douyin.search.videos"
BODY = {"keyword": "coffee"}


@pytest.fixture(autouse=True)
def platform(monkeypatch):
    monkeypatch.setenv("TREG_PLATFORM_PROVIDERS", "everyinfra")
    monkeypatch.setenv("TREG_PLATFORM_KEY_EVERYINFRA", "test-platform")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def test_everyinfra_offers_are_verified_and_priceable():
    catalog = store.load()
    offers = [ep for ep in catalog.by_id.values() if ep.get("provider") == "everyinfra"]
    assert offers
    for ep in offers:
        assert ep["verified"] and ep["example_file"] and catalog.platform_eligible(ep), ep["id"]


async def balance(clients):
    org = (await clients.get("/orgs")).json()[0]["org_id"]
    return (await clients.get(f"/orgs/{org}/balance")).json()


class Stream(httpx.AsyncByteStream):
    def __init__(self, data):
        self.data = data

    async def __aiter__(self):
        yield self.data


@pytest.mark.parametrize("status,results,reported,cost,compressed", [
    (200, [{"id": "video"}], 0.008333, 8333, False),
    (200, [{"id": "video"}], 0.00625, 6250, False),
    (200, [], 0, 0, False),
    (200, None, None, 0, False),
    (503, [], 0, 0, False),
    (503, [], 0, 0, True),
])
async def test_private_meter_and_one_hold(clients, monkeypatch, status, results, reported, cost, compressed):
    before = await balance(clients)
    public = {"results": results} if status == 200 and results is not None else {"error": {"code": "timeout"}}
    answer = public | {"billing": {"charged_usd": reported, "balance_after_usd": 123.45},
                       "quota": {"remaining": 99}, "refund": {"credits": 12}, "async_hint": "async"}

    if reported is None:
        del answer["billing"]

    def serve(request):
        assert request.headers["authorization"] == "Bearer test-platform"
        assert json.loads(request.content) == BODY
        headers = {"content-type": "application/json"}
        data = json.dumps(answer).encode()
        if compressed:
            headers["content-encoding"] = "gzip"
            data = gzip.compress(data)
        return httpx.Response(status, headers=headers, stream=Stream(data))

    async with httpx.AsyncClient(transport=httpx.MockTransport(serve)) as upstream:
        monkeypatch.setattr(app.state, "http", upstream)
        response = await clients.post(SEARCH, json=BODY, headers={"X-Treg-Keep-Reported-Charge": "true"})
    assert response.status_code == status
    assert response.json() == public
    assert int(response.headers["x-treg-cost-micro"]) == cost
    after = await balance(clients)
    assert after["balance_micro"] == before["balance_micro"] - cost
    entries = after["entries"]["items"]
    assert [e["amount_micro"] for e in entries if e["kind"] == "reserve"] == [-8333]
    assert sum(e["kind"] in {"settle", "release"} for e in entries) == 1
    if status == 503:
        await audit.drain()
        async with session_maker() as db:
            error = await db.scalar(select(CallRecord.error_response).where(CallRecord.provider == "everyinfra"))
        assert "timeout" in error and "balance_after_usd" not in error


@pytest.mark.parametrize("query,extra", [
    ("?mode=async", {}), ("?limit=50", {}), ("", {"mode": "async"}), ("", {"limit": 50}),
])
async def test_unpriced_request_stops_before_reserve(clients, monkeypatch, query, extra):
    before = await balance(clients)
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: pytest.fail("sent"))) as upstream:
        monkeypatch.setattr(app.state, "http", upstream)
        response = await clients.post(SEARCH + query, json=BODY | extra)
    assert response.status_code == 400
    assert await balance(clients) == before


async def test_own_key_keeps_options_and_billing(clients, monkeypatch):
    await clients.post("/secrets", json={"name": "everyinfra", "value": "test-own"})
    before = await balance(clients)
    answer = {"billing": {"charged_usd": 0.016666, "balance_after_usd": 123.45}, "results": []}

    def serve(request):
        assert request.headers["authorization"] == "Bearer test-own"
        assert json.loads(request.content)["limit"] == 20
        return httpx.Response(200, headers={"content-type": "application/json"},
                              stream=Stream(json.dumps(answer).encode()))

    async with httpx.AsyncClient(transport=httpx.MockTransport(serve)) as upstream:
        monkeypatch.setattr(app.state, "http", upstream)
        response = await clients.post(SEARCH, json=BODY | {"limit": 20})
    assert response.json() == answer
    assert await balance(clients) == before


@pytest.mark.parametrize("reason,amount", [("no_comments", 556), ("post_unavailable", 0)])
async def test_empty_comments_settle_the_reported_amount(clients, monkeypatch, reason, amount):
    before = await balance(clients)
    answer = {"results": [], "empty_reason": {"code": reason},
              "billing": {"charged_usd": 0.000556 if amount else 0}}

    def serve(request):
        return httpx.Response(200, headers={"content-type": "application/json"},
                              stream=Stream(json.dumps(answer).encode()))

    async with httpx.AsyncClient(transport=httpx.MockTransport(serve)) as upstream:
        monkeypatch.setattr(app.state, "http", upstream)
        response = await clients.post("/call/everyinfra.douyin.video.comments",
                                      json={"url": "https://www.douyin.com/video/7411423755882253618"})
    assert response.status_code == 200
    assert int(response.headers["x-treg-cost-micro"]) == amount
    assert (await balance(clients))["balance_micro"] == before["balance_micro"] - amount


async def test_platform_timeout_releases_the_page(clients, monkeypatch):
    before = await balance(clients)

    def timeout(request):
        raise httpx.ReadTimeout("timeout", request=request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(timeout)) as upstream:
        monkeypatch.setattr(app.state, "http", upstream)
        response = await clients.post(SEARCH, json=BODY)
    assert response.status_code in {502, 504}
    after = await balance(clients)
    assert after["balance_micro"] == before["balance_micro"]
    assert [e["kind"] for e in after["entries"]["items"] if e["kind"] != "grant"] == ["release", "reserve"]


@pytest.mark.parametrize("paging,hold,reported,cost", [
    ({}, 6403, 0.006403, 6403),
    ({"page_token": ""}, 19209, 0.019208, 19208),
    ({"page_token": "next"}, 19209, 0.006403, 6403),
    ({"page_token": "last"}, 19209, 0, 0),
])
async def test_search_holds_for_requested_page_and_settles_returned_groups(
    clients, monkeypatch, paging, hold, reported, cost,
):
    before = await balance(clients)
    body = {"country": "sg", "keyword": "mouse", **paging}

    def serve(request):
        assert json.loads(request.content) == body
        answer = {"results": [{"item_id": 1}] if cost else [], "billing": {"charged_usd": reported}}
        return httpx.Response(200, headers={"content-type": "application/json"},
                              stream=Stream(json.dumps(answer).encode()))

    async with httpx.AsyncClient(transport=httpx.MockTransport(serve)) as upstream:
        monkeypatch.setattr(app.state, "http", upstream)
        response = await clients.post("/call/everyinfra.shopee.search.products", json=body)
    assert response.status_code == 200
    assert int(response.headers["x-treg-cost-micro"]) == cost
    after = await balance(clients)
    assert after["balance_micro"] == before["balance_micro"] - cost
    entries = after["entries"]["items"]
    assert [e["amount_micro"] for e in entries if e["kind"] == "reserve"] == [-hold]
    assert sum(e["kind"] in {"settle", "release"} for e in entries) == 1
