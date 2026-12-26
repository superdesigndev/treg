"""A per-row price holds the rows the caller can be billed and settles the rows the provider returned
or reported, as the ledger sees it."""

from __future__ import annotations

import httpx
import pytest
from httpx import AsyncClient

from treg import api as A
from treg.config import get_settings
from treg.domain.catalog import store as catalog_store
from treg.domain.catalog.schema import V2Row, served

from test_marketplace_call import _dropleads_response, _entries

REFDOMAINS = "seranking.web.linking_domains.list"
LOOKALIKE = "findymail.lookalike.search"


@pytest.fixture
def platform(monkeypatch):
    def enable(provider: str) -> None:
        monkeypatch.setenv(f"TREG_PLATFORM_KEY_{provider.upper()}", f"PLATFORM-{provider}")
        monkeypatch.setenv("TREG_PLATFORM_PROVIDERS", provider)
        get_settings.cache_clear()
    yield enable
    get_settings.cache_clear()


def _declare(monkeypatch, endpoint_id: str, **keys) -> None:
    """Price the row this way, whatever its file declares."""
    row = catalog_store.load().by_id[endpoint_id]
    for key in ("price", "reserve", "settle", "bill", "expect", "error", "miss"):
        monkeypatch.delitem(row, key, raising=False)
    parsed = V2Row.model_validate({
        "id": endpoint_id, "method": row["method"], "path": row["path"], **keys,
        "provenance": {"source": "docs", "source_url": "https://example.com", "checked": "2026-10-01",
                       "confidence": "documented"}})
    for key, value in served(parsed, row.get("input") or {}).items():
        monkeypatch.setitem(row, key, value)


async def _hold_and_charge(clients: AsyncClient, before: int) -> tuple[int, int]:
    entries = (await _entries(clients))[:-before or None]
    reserve = [-e["amount_micro"] for e in entries if e["kind"] == "reserve"]
    settle = [-e["amount_micro"] for e in entries if e["kind"] == "settle"]
    return reserve[0], settle[0]


@pytest.mark.parametrize(("query", "top", "returned", "hold", "charge"), [
    ({"limit": "300"}, 10_000, 250, 300 * 100, 250 * 100),
    ({"limit": "300"}, 10_000, 400, 300 * 100, 400 * 100),        # the provider returned more than asked
    ({}, 10_000, 100, 100 * 100, 100 * 100),
])
async def test_declared_rows_hold_the_asked_limit_and_settle_the_returned_rows(
    clients: AsyncClient, monkeypatch, platform, query, top, returned, hold, charge,
):
    platform("seranking")
    _declare(monkeypatch, REFDOMAINS,
             price={"value": "0.0001"},
             reserve={"rows": {"param": "query.limit",
                               "default": {"value": 100, "source": "observed"}, "max": top}},
             settle={"count": {"path": "response.refdomains"}})

    def upstream(request):
        return _dropleads_response(200, {"refdomains": [{"refdomain": f"d{i}.com"} for i in range(returned)]})

    async with AsyncClient(transport=httpx.MockTransport(upstream)) as vendor:
        monkeypatch.setattr(A.app.state, "http", vendor)
        before = len(await _entries(clients))
        r = await clients.get(f"/call/{REFDOMAINS}", params={"target": "example.com", "mode": "domain", **query})
    assert r.status_code == 200, r.text
    assert int(r.headers["X-Treg-Cost-Micro"]) == charge
    assert await _hold_and_charge(clients, before) == (hold, charge)


@pytest.mark.parametrize(("limit", "hold"), [(15, 2 * 50_000), (20, 2 * 50_000), (21, 3 * 50_000)])
async def test_a_block_priced_row_holds_whole_blocks(
    clients: AsyncClient, monkeypatch, platform, limit, hold,
):
    platform("findymail")
    _declare(monkeypatch, LOOKALIKE,
             price={"value": "0.05", "per": 10, "round": "up"},
             reserve={"rows": {"param": "body.limit",
                               "default": {"value": 10, "source": "docs"}, "max": 10_000}},
             settle={"reported": {"path": "response.credits_used", "unit": "usd"}})
    credits = -(-limit // 10)

    def upstream(request):
        return _dropleads_response(200, {"companies": [{}] * limit, "credits_used": credits * 0.05})

    async with AsyncClient(transport=httpx.MockTransport(upstream)) as vendor:
        monkeypatch.setattr(A.app.state, "http", vendor)
        before = len(await _entries(clients))
        r = await clients.post(f"/call/{LOOKALIKE}", json={"seed": "stripe.com", "limit": limit})
    assert r.status_code == 200, r.text
    assert await _hold_and_charge(clients, before) == (hold, credits * 50_000)
