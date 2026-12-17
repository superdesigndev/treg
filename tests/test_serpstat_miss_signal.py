"""A Serpstat "no data" answer (HTTP 200, JSON-RPC error 32017) is a catalog miss; the caller is
told so by X-Treg-Result-State: empty, as on the one Serpstat row that has a verified adapter."""
import pytest

from treg.config import get_settings

MISS_32017 = b'{"id":"1","error":{"code":32017,"message":"Data not found","data":null}}'
MISS_32000 = b'{"id":"1","error":{"code":-32000,"message":"Keyword not found","data":{}}}'
NO_ID = b'{"id":null,"error":{"code":400,"message":"JSON RPC 2.0 Request need id param (number or string)","data":null}}'
HIT = b'{"id":"1","result":{"data":[{"keyword":"coffee","region_queries_count":1}],"summary_info":{}}}'

REQUESTS = {
    "serpstat.google.keywords.volume": {"id": "1", "method": "SerpstatKeywordProcedure.getKeywordsInfo",
                                        "params": {"keywords": ["zzqxv plumber dentist"], "se": "g_lb"}},
    "serpstat.google.domain.ranked_keywords": {"id": "1", "method": "SerpstatDomainProcedure.getDomainKeywords",
                                               "params": {"domain": "zzqxv-nonexistent-example.com", "se": "g_us", "size": 10}},
    "serpstat.google.keywords.ideas": {"id": "1", "method": "SerpstatKeywordProcedure.getRelatedKeywords",
                                       "params": {"keyword": "zzqxv plumber dentist", "se": "g_lb", "size": 5}},
    "serpstat.google.serp.organic": {"id": "1", "method": "SerpstatKeywordProcedure.getKeywordTop",
                                     "params": {"keyword": "zzqxv plumber dentist", "se": "g_lb", "filters": {"top_size": 3}}},
}


@pytest.fixture
def serpstat_platform(monkeypatch):
    monkeypatch.setenv("TREG_PLATFORM_KEY_SERPSTAT", "platform-serpstat-key")
    monkeypatch.setenv("TREG_PLATFORM_PROVIDERS", "serpstat")
    get_settings.cache_clear()
    yield
    monkeypatch.delenv("TREG_PLATFORM_KEY_SERPSTAT", raising=False)
    monkeypatch.delenv("TREG_PLATFORM_PROVIDERS", raising=False)
    get_settings.cache_clear()


async def _call(clients, monkeypatch, ep, answer):
    from treg.application.call import service as call_service
    from test_marketplace_call import _fake_relay

    monkeypatch.setattr(call_service, "relay", _fake_relay(200, answer))
    return await clients.post(f"/call/{ep}", json=REQUESTS[ep])


@pytest.mark.parametrize("ep", list(REQUESTS))
@pytest.mark.parametrize("answer", [MISS_32017, MISS_32000])
async def test_serpstat_no_data_answer_is_signalled_empty(clients, monkeypatch, serpstat_platform, ep, answer):
    r = await _call(clients, monkeypatch, ep, answer)
    assert r.status_code == 200
    assert r.content == answer  # provider bytes relayed unchanged
    assert r.headers.get("X-Treg-Result-State") == "empty"
    assert "X-Treg-Upstream-Failed" not in r.headers


@pytest.mark.parametrize("ep", ["serpstat.google.keywords.volume", "serpstat.google.domain.ranked_keywords"])
async def test_serpstat_miss_keeps_its_charge(clients, monkeypatch, serpstat_platform, ep):
    r = await _call(clients, monkeypatch, ep, MISS_32017)
    assert r.headers.get("X-Treg-Cost-Micro") == "500"
    free = await _call(clients, monkeypatch, ep, MISS_32000)
    assert free.headers.get("X-Treg-Cost-Micro") == "0"


@pytest.mark.parametrize("ep", ["serpstat.google.keywords.volume", "serpstat.google.domain.ranked_keywords"])
async def test_serpstat_request_errors_stay_upstream_failed_not_empty(clients, monkeypatch, serpstat_platform, ep):
    r = await _call(clients, monkeypatch, ep, NO_ID)
    assert r.status_code == 200
    assert "X-Treg-Result-State" not in r.headers
    assert r.headers.get("X-Treg-Upstream-Failed") == "result=null"


@pytest.mark.parametrize("ep", ["serpstat.google.keywords.volume", "serpstat.google.domain.ranked_keywords"])
async def test_serpstat_hit_is_not_signalled_empty(clients, monkeypatch, serpstat_platform, ep):
    r = await _call(clients, monkeypatch, ep, HIT)
    assert r.status_code == 200
    assert "X-Treg-Result-State" not in r.headers
