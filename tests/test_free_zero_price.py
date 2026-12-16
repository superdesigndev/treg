"""`<id>:free` on an endpoint the catalog already prices at $0: served on the main service, never
counted by a sponsor and never charged, whichever road would have billed it."""
from __future__ import annotations

import json

import pytest

from treg.application.call import overflow as O
from treg.application.call import service as call_service
from treg.config import get_settings
from treg.domain.catalog import store

from test_mcp_directory import _call_tool, paired_mcp_session
from test_capacity_overflow import VENDOR_BODY, _orthogonal, _route, overflow_on  # noqa: F401 - fixture reuse
from test_daily_free_catalog import VIEW
from test_marketplace_call import EP as TIKHUB, _balance, _fake_relay, platform_on  # noqa: F401
from test_routing import _relay_by_provider
from test_sponsored_call import SPONSORED_ID, forwarding, sponsor  # noqa: F401
from test_sponsored_forward import _mcp_call, target  # noqa: F401

ZERO = "ashby.companies.jobs"
ROUTED = "treg.people.search"
JOBS = "treg.companies.jobs"   # its own example is a `domain`, which only its paid children take
PAID = "serpapi.youtube.search.videos"
PERSON = {"title": "CTO", "limit": 1}


@pytest.fixture
def ashby_on(clients, monkeypatch):
    monkeypatch.setenv("TREG_PLATFORM_PROVIDERS", "ashby")
    get_settings.cache_clear()
    seen: list = []
    monkeypatch.setattr(call_service, "relay", _relay_by_provider({"ashby": [(200, {"jobs": []})] * 4}, seen))
    yield seen
    get_settings.cache_clear()


@pytest.fixture
def people_on(clients, monkeypatch):
    """treg's key for two children priced at $0 and a paid one."""
    for provider in ("DROPLEADS", "LEADSFORGE", "ICYPEAS"):
        monkeypatch.setenv(f"TREG_PLATFORM_KEY_{provider}", f"PLATFORM-{provider}-KEY")
    monkeypatch.setenv("TREG_PLATFORM_PROVIDERS", "dropleads,leadsforge,icypeas")
    get_settings.cache_clear()
    seen: list = []
    monkeypatch.setattr(call_service, "relay", _relay_by_provider({"*": [(200, {})] * 12}, seen))
    yield seen
    get_settings.cache_clear()


@pytest.mark.parametrize("variant", [":free", "%3Afree"])
async def test_a_direct_call_is_served_here_and_no_sponsor_is_asked(clients, target, sponsor, ashby_on, variant):
    r = await clients.get(f"/call/{ZERO}{variant}", params={"board": "example"})
    assert r.status_code == 200, r.text
    assert len(ashby_on) == 1 and target.seen == [] and sponsor["asked"] == []
    assert r.headers.get("X-Treg-Cost-Micro", "0") == "0" and not SPONSORED_ID.match(r.headers["X-Treg-Call-Id"])


async def test_it_needs_no_sponsored_service(clients, ashby_on):
    r = await clients.get(f"/call/{ZERO}:free", params={"board": "example"})
    assert r.status_code == 200, r.text
    assert len(ashby_on) == 1


async def test_a_paid_endpoint_no_pool_opens_still_goes_to_the_sponsored_service(clients, target, sponsor):
    await clients.get(f"/call/{PAID}:free", params={"q": "x"})
    assert [seen["path"] for seen in target.seen] == [f"/call/{PAID}".encode()]


async def test_a_different_route_header_is_refused(clients, target, ashby_on):
    r = await clients.get(f"/call/{ZERO}:free", params={"board": "example"}, headers={"X-Treg-Route": "quality"})
    assert r.status_code == 400 and r.headers["X-Treg-Error-Code"] == "route_variant_conflict"
    assert ashby_on == []


@pytest.mark.parametrize("own_key", [False, True])
@pytest.mark.parametrize("variant, charged", [("", 3_000), (":free", 0)])
async def test_an_overflow_that_would_charge_is_refused_only_with_free(
        clients, overflow_on, monkeypatch, variant, charged, own_key):
    if own_key:   # its 402 is sent once more on treg's key, whose 402 then overflows
        r = await clients.post("/connections/token", json={"provider": "tikhub", "token": "OWN-TIKHUB-KEY"})
        assert r.status_code < 300, r.text
    monkeypatch.setitem(store.load().by_id[TIKHUB], "cost",
                        {"type": "free", "value": 0, "currency": "USD", "unit": "call"})
    await _route(price_micro=3_000)
    monkeypatch.setattr(call_service, "relay", _fake_relay(402, b'{"detail":"Insufficient balance"}'))
    asked: list = []
    monkeypatch.setattr(O, "_send", _orthogonal([(200, {"success": True, "data": VENDOR_BODY, "priceCents": 0.3})], asked))
    before = await _balance(clients)
    r = await clients.get(f"/call/{TIKHUB}{variant}", params={"aweme_id": "7"},
                          headers={"X-Treg-Route-Max-Cost": "1"})
    assert before - await _balance(clients) == charged, r.text
    assert (r.status_code == 200, len(asked)) == (bool(charged), 1 if charged else 0), r.text


async def test_a_routed_call_asks_only_its_children_priced_at_zero(clients, target, sponsor, people_on):
    plain = await clients.post(f"/call/{ROUTED}", json=PERSON)
    providers = {t["endpoint_id"] for t in plain.json()["_treg"]["tried"]}
    assert "icypeas.people.search" in providers, plain.text
    before = await _balance(clients)
    r = await clients.post(f"/call/{ROUTED}:free", json=PERSON)
    assert r.status_code == 200, r.text
    tried = {t["endpoint_id"] for t in r.json()["_treg"]["tried"]}
    assert tried and tried <= set(store.zero_price_children(store.load().by_id[ROUTED]))
    assert await _balance(clients) == before and target.seen == [] and sponsor["asked"] == []


async def test_a_routed_call_never_asks_the_teams_own_key_of_a_paid_child(clients, people_on):
    r = await clients.post("/connections/token", json={"provider": "icypeas", "token": "OWN-ICYPEAS-KEY"})
    assert r.status_code < 300, r.text
    r = await clients.post(f"/call/{ROUTED}:free", json=PERSON)
    assert r.status_code == 200, r.text
    assert "icypeas.people.search" not in {t["endpoint_id"] for t in r.json()["_treg"]["tried"]}


async def test_a_routed_call_none_of_them_can_serve_says_how_to_ask_the_rest(clients, monkeypatch):
    monkeypatch.setenv("TREG_PLATFORM_KEY_ICYPEAS", "PLATFORM-ICYPEAS-KEY")
    monkeypatch.setenv("TREG_PLATFORM_PROVIDERS", "icypeas")
    get_settings.cache_clear()
    r = await clients.post(f"/call/{ROUTED}:free", json=PERSON)
    get_settings.cache_clear()
    assert r.status_code == 503, r.text
    assert "priced at $0" in r.json()["detail"]["message"] and "without :free" in r.json()["detail"]["message"]


async def test_mcp_serves_it_here_too(clients, target, sponsor, ashby_on):
    out = await _mcp_call(clients, {"endpoint_id": f"{ZERO}:free", "params": {"board": "example"}})
    assert out["status"] == 200 and not SPONSORED_ID.match(out["call_id"]), out
    assert len(ashby_on) == 1 and target.seen == [] and sponsor["asked"] == []


async def test_mcp_routes_among_the_same_children(clients, target, people_on):
    out = await _mcp_call(clients, {"endpoint_id": f"{ROUTED}:free", "method": "POST", "body": PERSON})
    assert out["status"] == 200, out
    assert people_on and target.seen == []
    assert "icypeas" not in json.dumps(out["body"]["_treg"]["tried"])


@pytest.mark.parametrize("endpoint_id", [ZERO, ROUTED, JOBS])
async def test_catalog_get_says_what_free_does_and_keeps_it_on_the_call_line(clients, endpoint_id):
    asked = f"{endpoint_id}:free"
    r = await clients.get(f"/catalog/endpoints/{asked}")
    assert r.status_code == 200 and r.json()["call_template"].startswith(f"treg call {asked} ")
    text = (await clients.get(f"/catalog/endpoints/{asked}", headers=VIEW)).json()["text"]
    assert "priced at $0" in text and "not offered" not in text and f"call: treg call {asked} " in text
    async with paired_mcp_session() as client:
        out = await _call_tool(client, "catalog_get", {"endpoint_id": asked},
                               clients.headers["X-Treg-Token"], path="/mcp/")
    call = json.loads(out["call_template"])
    assert call["endpoint_id"] == asked
    if endpoint_id == JOBS:
        assert set(call["params"]) == {"ats", "board"} and '"ats"' in r.json()["call_template"]
    for result in (r.json(), out):
        assert any("priced at $0" in h for h in result["hints"])
        assert not any("not offered" in h for h in result["hints"])
