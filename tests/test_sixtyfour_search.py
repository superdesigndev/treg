"""Sixtyfour's people search on treg's key: a bounded first page, or a cursor alone."""
import json

import pytest

from conftest import verified_signup
from test_asynctasks import _response

from treg.application.call import resolve, service, settle
from treg.config import get_settings
from treg.domain.catalog import store
from treg.infra.db import session_maker
from treg.models import AsyncResourceRecord

FIRST = {"query": "designers in Berlin", "mode": "people", "page_size": 10, "max_results": 10,
         "persist_history": False, "output_shape": "raw"}


@pytest.fixture
def ep():
    return store.load().by_id["sixtyfour.people.search"]


@pytest.mark.parametrize("body", [FIRST, {"cursor": "abc"}])
def test_both_pages_are_served(ep, body):
    raw = json.dumps(body).encode()
    resolve._enforce_strict_body(ep, raw)
    resolve._enforce_platform_request(ep, raw)


@pytest.mark.parametrize(("body", "parameter"), [
    ({"cursor": ""}, "body.cursor"),
    ({"cursor": "abc", "query": "designers"}, "body.query"),
    ({**FIRST, "cursor": "abc"}, "body.max_results"),
    ({}, "body.query"),
    ({**FIRST, "query": ""}, "body.query"),
    ({**FIRST, "persist_history": True}, "body.persist_history"),
    ({**FIRST, "persist_history": 0}, "body.persist_history"),
    ({**FIRST, "mode": "company"}, "body.mode"),
    *(({k: v for k, v in FIRST.items() if k != name}, f"body.{name}") for name in FIRST),
])
def test_any_other_request_is_refused_before_a_hold(ep, body, parameter):
    with pytest.raises(resolve.ResolutionFailed) as refused:
        resolve._enforce_platform_request(ep, json.dumps(body).encode())
    assert refused.value.detail["parameter"] == parameter


@pytest.mark.parametrize("body", [FIRST, {"cursor": "abc"}])
def test_both_pages_hold_ten_rows(ep, body):
    cost = store.load().cost_view(ep["cost"], "sixtyfour")
    assert resolve._platform_estimate_micro(cost, {}, json.dumps(body).encode()) == 300_000


@pytest.mark.parametrize(("rows", "charge", "micro"), [
    (0, None, 0), (1, None, 30_000), (1, 0.1, 30_000), (1, 0.2, 60_000), (2, 0, 0),
])
def test_a_null_charge_settles_at_the_rows_returned(rows, charge, micro):
    mk = resolve.MarketplaceCall(
        tool=None, upstream="https://api.sixtyfour.ai/search/query", consumed=set(), provider="sixtyfour",
        endpoint_id="sixtyfour.people.search", tier="platform", estimate_micro=300_000,
        cost_type="per_result", unit_micro=300_000, reported_charge_unit_micro=300_000, request_data={})
    body = json.dumps({"results": [{}] * rows, "charge_credits": charge}).encode()
    assert settle._observed_cost_micro(mk, body) == micro


@pytest.mark.parametrize("account", ["primary", "b"])
async def test_a_next_page_stays_with_its_team_and_account(clients, monkeypatch, account):
    monkeypatch.setenv("TREG_PLATFORM_KEY_SIXTYFOUR", "key-primary")
    monkeypatch.setenv("TREG_PLATFORM_PROVIDERS", "sixtyfour")
    monkeypatch.setenv("TREG_PLATFORM_ACCOUNTS",
                       json.dumps({"sixtyfour": {"b": {"platform_key_sixtyfour": "key-b"}}}))
    get_settings.cache_clear()
    used = []

    async def fake_relay(*args, **kwargs):
        used.append(next((account for account in ("b",) if f"sixtyfour/{account}" in repr((args, kwargs))),
                         "primary"))
        return _response(200, {"results": [], "has_more": True, "next_cursor": "page-2", "charge_credits": 0})

    monkeypatch.setattr(service, "relay", fake_relay)
    try:
        assert (await clients.post("/call/sixtyfour.people.search", json=FIRST)).status_code == 200
        async with session_maker() as db:
            row = (await db.execute(resolve.select(AsyncResourceRecord))).scalars().one()
            assert (row.resource_id, row.key_slot or "primary") == ("page-2", used[0])
            row.key_slot = account
            await db.commit()
        for _ in range(3):
            page = await clients.post("/call/sixtyfour.people.search", json={"cursor": "page-2"})
            assert page.status_code == 200, page.text
        assert used[1:] == [account] * 3
        other = await verified_signup(clients, json={"email": "cursor-stranger@example.com"})
        stranger = {"X-Treg-Token": other.json()["token"]}
        refused = await clients.post("/call/sixtyfour.people.search", json={"cursor": "page-2"}, headers=stranger)
        assert refused.status_code == 403
        assert len(used) == 4, "a cursor of another team never reaches Sixtyfour"
    finally:
        get_settings.cache_clear()
