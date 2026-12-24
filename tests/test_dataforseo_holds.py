"""What a DataForSEO call holds on treg's key follows the size of the request."""
from __future__ import annotations

import pytest
from test_asynctasks import _response
from test_dataforseo_async import TASK_A, _envelope, _task, dfs_platform  # noqa: F401

from treg.application.call import service as call_service
from treg.domain.catalog import store as catalog_store


@pytest.mark.parametrize(("endpoint", "task", "usd"), [
    ("google.domain.ranked_keywords", {"target": "a.com", "limit": 1000}, 0.132),
    ("google.domain.ranked_keywords", {"target": "a.com"}, 0.024),
    ("google.serp.organic", {"keyword": "tea"}, 0.004),
    ("google.serp.organic", {"keyword": "tea", "resolve_poisoned_results": False}, 0.002),
    ("google.serp.organic", {"keyword": "site:a.com tea", "depth": 100}, 0.102),
    ("business-data-business-listings-search-live", {"limit": 1000}, 0.372),
    ("web.linking_domains.list", {"target": "a.com", "limit": 1000}, 0.06),
    ("dataforseo-labs-google-bulk-traffic-estimation-live", {"targets": ["a.com"] * 1000}, 0.132),
    ("dataforseo-labs-google-historical-bulk-traffic-estimation-live", {"targets": ["a.com"] * 500}, 0.72),
    ("domain-analytics-technologies-domains-by-technology-live", {"technologies": ["Nginx"], "limit": 500}, 0.612),
    ("ai-optimization-llm-mentions-search-mentions-live", {"limit": 500}, 0.6),
])
async def test_a_cost_ceiling_below_what_the_request_can_cost_refuses_it_unsent(
        clients, monkeypatch, dfs_platform, endpoint, task, usd):
    sent = []

    async def relay(*args, **kwargs):
        sent.append(1)
        return _response(200, _envelope([_task(TASK_A, 20000, 0.0001, result=[{"items": []}])]))

    monkeypatch.setattr(call_service, "relay", relay)

    async def call(ceiling: float):
        return await clients.post(f"/call/dataforseo.{endpoint}", json=[task],
                                  headers={"X-Treg-Route-Max-Cost": f"{ceiling:.6f}"})

    below = await call(usd - 0.0001)
    assert below.status_code == 402 and "route_max_cost" in below.text and sent == []
    at = await call(usd)
    assert at.status_code == 200, at.text
    assert at.headers["X-Treg-Cost-Micro"] == "100", "the reported charge is still the bill"


def test_a_routed_price_includes_what_a_provider_bills_per_call():
    cat = catalog_store.load()
    for routed, child in (("treg.web.url.metrics", "dataforseo.web.url.metrics"),
                          ("treg.google.keywords.ideas", "dataforseo.google.keywords.ideas")):
        low, high = cat.by_id[routed]["cost_range_usd"]
        row = cat.by_id[child]
        assert row["cost"]["value"] < low
        assert low <= round(row["cost"]["value"] + row["cost"]["call_fee"], 9) <= high
