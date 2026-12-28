"""The sibling limit applies only to MCP catalog_get answers in the cap_10 arm."""
from __future__ import annotations

import json

import jsonschema
import pytest

from test_cli_discovery_analytics import CLI
from test_mcp_catalog_get_analytics import CHILD_ID, ROUTED_ID, _get, _props, _schema
from test_mcp_directory import paired_mcp_session
from treg import mcp
from treg.config import get_settings


def _config(arm="cap_10"):
    cap = 100 if arm == "cap_10" else 0
    return json.dumps({"mcp_get_siblings": {"arms": {"control": 100 - cap, "cap_10": cap},
                                            "salt": "get-siblings"}})


@pytest.mark.parametrize("arm", [None, "control", "cap_10"])
async def test_catalog_get_siblings_follow_http_ranking(clients, monkeypatch, posthog_events, arm):
    monkeypatch.setattr(get_settings(), "output_experiments", _config(arm) if arm else "")
    response = await clients.get(f"/catalog/endpoints/{CHILD_ID}")
    assert response.is_success
    full = response.json()
    assert len(full["siblings"]) > 10 and "siblings_total" not in full
    assert full["siblings_ranked"] and full["siblings"][0]["kind"] == "routed"

    async with paired_mcp_session() as client:
        text, structured = await _get(client, clients.headers["X-Treg-Token"], CHILD_ID)
    schema = await _schema()
    assert "siblings_total" in schema["properties"]
    jsonschema.validate(structured, schema)
    expected = full["siblings"][:10] if arm == "cap_10" else full["siblings"]
    for answer in (text, structured):
        assert "siblings_ranked" not in answer
        assert [s["id"] for s in answer["siblings"]] == [s["id"] for s in expected]
        if arm == "cap_10":
            assert answer["siblings_total"] == len(full["siblings"])
        else:
            assert "siblings_total" not in answer
    props = await _props(posthog_events)
    assert props.get("exp_mcp_get_siblings") == arm
    assert props["siblings_eligible"] is True
    assert props["siblings_count"] == len(expected)


async def test_no_total_for_routing_plans(clients, monkeypatch):
    monkeypatch.setattr(get_settings(), "output_experiments", _config())
    async with paired_mcp_session() as client:
        text, structured = await _get(client, clients.headers["X-Treg-Token"], ROUTED_ID)
    assert "siblings_total" not in text and "siblings_total" not in structured
    assert text["endpoint"]["routes"] and "siblings" not in text and not structured.get("siblings")


async def test_cli_discovery_omits_mcp_sibling_arm(clients, monkeypatch, posthog_events):
    monkeypatch.setattr(get_settings(), "output_experiments", _config())
    headers = CLI | {"X-Treg-View": "1"}
    response = await clients.get(f"/catalog/endpoints/{CHILD_ID}", headers=headers)
    assert response.is_success and len(response.json()["data"]["siblings"]) > 10
    assert (await clients.get("/catalog/search", params={"q": CHILD_ID}, headers=headers)).is_success
    for event in ("catalog_get_called", "catalog_search_called"):
        captured, = await posthog_events(event)
        assert captured["properties"]["source"] == "cli"
        assert "exp_mcp_get_siblings" not in captured["properties"]


@pytest.mark.parametrize("count", [0, 10])
async def test_short_lists_keep_the_original_order_without_a_total(clients, monkeypatch, posthog_events, count):
    rows = [{"id": f"option-{i}", "kind": "routed" if i == 9 else "data"} for i in range(count)]

    async def answer(endpoint_id, reader, *, include_daily_free):
        return 200, {"endpoint": {"id": endpoint_id}, "siblings": rows}

    monkeypatch.setattr(get_settings(), "output_experiments", _config())
    monkeypatch.setattr(mcp, "_endpoint_answer", answer)
    async with paired_mcp_session() as client:
        text, structured = await _get(client, clients.headers["X-Treg-Token"], CHILD_ID)
    assert text["siblings"] == structured["siblings"] == rows
    assert (await _props(posthog_events))["siblings_eligible"] is False
    assert "siblings_total" not in text and "siblings_total" not in structured


@pytest.mark.parametrize("ranked", [False, True])
@pytest.mark.parametrize("count", [2, 12])
def test_cap_keeps_all_routes_and_preserves_relative_order(ranked, count):
    routed = [{"id": f"route-{i}", "kind": "routed"} for i in range(count)]
    direct = [{"id": f"direct-{i}"} for i in reversed(range(12))]
    rows = routed + direct if ranked else direct[:6] + routed + direct[6:]
    kept, total = mcp._cap_siblings(rows, ranked=ranked)
    assert kept == routed + direct[:max(0, 10 - count)]
    assert total == len(rows)
