"""A routed phone find says what the numbering plan assigns the number to, beside the provider's `line_type`.

`output.line_type` is the provider's label (or `mobile` because the provider's field is a mobile
field) and is returned as the child said. `_treg.numbering_plan` is read offline from the number,
so a landline, toll-free or premium-rate number labelled mobile is visible as such."""

from __future__ import annotations

import pytest
from httpx import AsyncClient

from treg.application.call import route as call_route
from treg.application.call import service as call_service
from treg.domain.catalog import store as catalog_store

from test_marketplace_call import platform_on  # noqa: F401
from test_route_verify_phone import _quickenrich, _relay, quickenrich_on  # noqa: F401

FIND = "treg.people.phone.find"
ASK = {"first_name": "Jane", "last_name": "Doe", "domain": "example.com"}


def test_only_the_phone_find_contract_asks_for_the_numbering_plan():
    contracts = catalog_store.load().contracts
    assert contracts["people.phone.find"].numbering_plan is True
    assert not [cap for cap, c in contracts.items() if c.numbering_plan and cap != "people.phone.find"]


@pytest.mark.parametrize("output,plan", [
    ({"phone": "302101234567", "country_code": "GR"}, {"region": "GR", "line_type": "fixed_line"}),
    ({"phone": "2101234567", "country_code": "GR"}, {"region": "GR", "line_type": "fixed_line"}),
    ({"phone": "020 7946 0123", "country_code": "GB"}, {"region": "GB", "line_type": "fixed_line"}),
    ({"phone": "+44 20 7946 0123"}, {"region": "GB", "line_type": "fixed_line"}),
    ({"phone": "00442079460123"}, {"region": "GB", "line_type": "fixed_line"}),
    ({"phone": "448001234567", "country_code": "GB"}, {"region": "GB", "line_type": "toll_free"}),
    ({"phone": "18005550123", "country_code": "US"}, {"region": "US", "line_type": "toll_free"}),
    ({"phone": "447400123456", "country_code": "GB"}, {"region": "GB", "line_type": "mobile"}),
    ({"phone": "4155550100", "country_code": "US"}, {"region": "US", "line_type": "fixed_line_or_mobile"}),
    # The provider's country is wrong and the digits are no valid international number: nothing is read.
    ({"phone": "5126020333", "country_code": "FR"}, None),
    # National digits that also parse as another country's valid number of the same line type are ambiguous.
    ({"phone": "4930123456", "country_code": "BR"}, None),
    ({"phone": "020 7946 0123"}, None),
    ({"phone": None}, None),
    ({}, None),
])
def test_the_plan_is_read_only_from_an_unambiguous_number(output, plan):
    assert call_route._numbering_plan(output) == plan


@pytest.mark.parametrize("phone,country,plan", [
    ("302101234567", "GR", {"region": "GR", "line_type": "fixed_line"}),
    ("442079460123", "GB", {"region": "GB", "line_type": "fixed_line"}),
    ("18005550123", "US", {"region": "US", "line_type": "toll_free"}),
    ("447400123456", "GB", {"region": "GB", "line_type": "mobile"}),
])
async def test_a_mobile_label_keeps_the_plan_reading_beside_it(
        clients: AsyncClient, quickenrich_on, monkeypatch, phone, country, plan):
    monkeypatch.setattr(call_service, "relay", _relay({"quickenrich": [_quickenrich(phone, country)]}, []))
    r = await clients.post(f"/call/{FIND}", json=ASK, headers={"X-Treg-Route-Prefer": "quickenrich"})
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["_treg"]["served_by"] == "quickenrich.people.phone.find"
    assert d["output"] == {"phone": phone, "line_type": "mobile", "country_code": country}
    assert d["_treg"]["numbering_plan"] == plan
    assert d["_treg"]["charged_micro"] == 4834


async def test_a_miss_carries_no_numbering_plan(clients: AsyncClient, quickenrich_on, monkeypatch):
    miss = (200, {"success": True, "message": "No records found", "code": 200, "data": [],
                  "meta": {"reason": "PHONE_NOT_FOUND"}})
    monkeypatch.setattr(call_service, "relay", _relay({"quickenrich": [miss]}, []))
    r = await clients.post(f"/call/{FIND}", json=ASK, headers={"X-Treg-Route-Prefer": "quickenrich"})
    assert r.status_code == 200, r.text
    assert "numbering_plan" not in r.json()["_treg"]
