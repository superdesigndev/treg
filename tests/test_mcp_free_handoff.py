"""Daily free guidance at the team MCP boundary, with the call service stubbed."""
from __future__ import annotations

import json

import httpx
import pytest

from conftest import stub_mcp_calls
from test_daily_free_catalog import JOB, sponsor as sponsor
from test_mcp_directory import _call_tool, paired_mcp_session
from treg import mcp
from treg.config import get_settings
from treg.ids import new_sponsored_call_id


EVENT = "mcp_free_handoff_evaluated"
DIRECT = "serpapi.google.serp.organic"
PAID = {"endpoint_id": JOB, "headers": {"X-Treg-Route-Exclude": "example"}}


def _configure(monkeypatch, arm):
    weight = 100 if arm == "handoff" else 0
    config = {"mcp_free_handoff": {"arms": {"control": 100 - weight, "handoff": weight},
                                    "salt": "free-handoff"}} if arm else {}
    monkeypatch.setattr(get_settings(), "output_experiments", json.dumps(config))


async def _call(clients, monkeypatch, tool, status, headers, body):
    seen = stub_mcp_calls(monkeypatch, lambda _: httpx.Response(status, headers=headers, json=body))
    async with paired_mcp_session() as client:
        out = await _call_tool(client, tool, {"endpoint_id": f"{JOB}:free?query=private-input", "body": {}},
                               clients.headers["X-Treg-Token"])
    assert len(seen) == 1 and seen[0].variant == "free"
    assert out["status"] == status and out["body"] == body and "paid_retry" not in out
    return out


@pytest.mark.parametrize("tool", ["call", "call_media"])
@pytest.mark.parametrize("arm", [None, "control", "handoff"])
@pytest.mark.parametrize("status,code,scope,kind", [
    (429, "sponsored_refused", "endpoint", "endpoint"),
    (429, "sponsored_refused", "team", "team"),
    (429, "sponsored_refused", "concurrency", None),
    (429, "sponsored_refused", None, None),
    (429, "sponsored_refused", "unknown", None),
    (400, "sponsored_over_cap", None, "free_call_max"),
    (200, "free_call_max", None, "free_call_max"),
    (200, "free_call_limit", "endpoint", "endpoint"),
    (200, "free_call_limit", "team", "team"),
    (200, "free_call_limit", "concurrency", None),
    (200, "free_call_limit", None, None),
])
async def test_free_handoff(clients, monkeypatch, posthog_events, tool, arm, status, code, scope, kind):
    _configure(monkeypatch, arm)
    call_id = new_sponsored_call_id()
    headers = {"X-Treg-Call-Id": call_id}
    detail = {"message": "Original refusal.", "paid_retry": PAID}
    if scope is not None:
        detail["limit_scope"] = scope
    if status == 200:
        headers.update({"X-Treg-Route-Stopped": code, "X-Treg-Route-Outcome": "miss"})
        body = {"output": [], "_treg": {"outcome": "miss", **detail}}
    else:
        headers.update({"X-Treg-Error": "1", "X-Treg-Error-Code": code, "Retry-After": "5"})
        body = {"detail": {"error": code, **detail}}
    out = await _call(clients, monkeypatch, tool, status, headers, body)
    if status != 200:
        assert out["retry_after"] == "5"
    assert not await posthog_events("mcp_call_recovery_shown")
    events = await posthog_events(EVENT)
    if not arm or not kind:
        assert not events and "hint" not in out
        return
    event, = events
    props = event["properties"]
    assert props["$process_person_profile"] is False and "$groups" not in props
    assert props["exp_mcp_free_handoff"] == props["arm"] == arm
    assert props["stop_kind"] == kind and props["tool"] == tool
    assert props["endpoint_id"] == JOB and props["call_ref"] == call_id and props["http_status"] == status
    assert props["hint_shown"] is (arm == "handoff")
    assert "private-input" not in json.dumps(props) and detail["message"] not in json.dumps(props)
    if arm == "control":
        assert "hint" not in out
        return
    hint = out["hint"]
    assert detail["message"] not in hint and "http" not in hint and "top up" not in hint
    assert hint.count("ask the user once") == 1 and "approval" in hint and "Router Pro" in hint
    assert "max_cost_usd" in hint and "balance" in hint and "credit" in hint
    if tool == "call_media":
        assert "X-Treg-Route-Max-Cost" in hint
    assert ("X-Treg-Route-Exclude" in hint) is (status == 200), "only a route that asked someone has providers to skip"
    if kind == "endpoint":
        assert "this :free endpoint" in hint and "before reset" in hint
    elif kind == "team":
        assert "any sponsored :free tool" in hint and "before reset" in hint and "$0" in hint
        assert "without :free" in hint
    elif status == 400:
        assert "nothing ran" in hint and "fewer results" in hint and "no match" not in hint
    else:
        assert "no match" in hint and "provider" in hint and "paid_retry" in hint


@pytest.mark.parametrize("tool", ["call", "call_media"])
@pytest.mark.parametrize("status,headers", [
    (429, {"X-Treg-Error-Code": "sponsored_refused"}),
    (400, {"X-Treg-Error-Code": "sponsored_over_cap"}),
    (429, {"X-Treg-Error": "1"}),
    (400, {"X-Treg-Error": "1", "X-Treg-Error-Code": "sponsored_refused"}),
    (429, {"X-Treg-Error": "1", "X-Treg-Error-Code": "sponsored_refused", "X-Treg-Idempotent-Replay": "true"}),
    (200, {"X-Treg-Route-Stopped": "free_call_max", "X-Treg-Call-Id": "ordinary"}),
    (200, {"X-Treg-Call-Id": new_sponsored_call_id()}),
    (200, {"X-Treg-Route-Stopped": "free_call_limit", "X-Treg-Call-Id": new_sponsored_call_id(),
           "X-Treg-Idempotent-Replay": "1"}),
])
async def test_untrusted_or_replayed_stops(clients, monkeypatch, posthog_events, tool, status, headers):
    _configure(monkeypatch, "handoff")
    detail = {"limit_scope": "team", "paid_retry": PAID}
    body = {"_treg": detail} if status == 200 else {
        "detail": {"error": "sponsored_refused" if status == 429 else "sponsored_over_cap", **detail}}
    out = await _call(clients, monkeypatch, tool, status, headers, body)
    if out.get("replayed") and tool == "call":
        assert "stored answer" in out["hint"] and "approval" not in out["hint"]
    else:
        assert "hint" not in out
    assert not await posthog_events(EVENT)


@pytest.mark.parametrize("status,code,scope", [
    (429, "sponsored_refused", "endpoint"), (429, "sponsored_refused", "team"), (400, "sponsored_over_cap", None)])
async def test_a_direct_tool_gets_no_routed_advice(clients, monkeypatch, status, code, scope):
    _configure(monkeypatch, "handoff")
    detail = {"error": code, "message": "Refused.", "paid_retry": {"endpoint_id": DIRECT}, **({"limit_scope": scope} if scope else {})}
    headers = {"X-Treg-Call-Id": new_sponsored_call_id(), "X-Treg-Error": "1", "X-Treg-Error-Code": code}
    stub_mcp_calls(monkeypatch, lambda _: httpx.Response(status, headers=headers, json={"detail": detail}))
    async with paired_mcp_session() as client:
        out = await _call_tool(client, "call", {"endpoint_id": f"{DIRECT}:free", "params": {"q": "x"}}, clients.headers["X-Treg-Token"])
    assert "approval" in out["hint"] and "max_cost_usd" in out["hint"]
    assert not any(word in out["hint"] for word in ("Router Pro", "routed ID", "X-Treg-Route-Exclude", "more expensive provider"))


async def test_a_providers_copy_of_the_stop_header_offers_nothing(clients, monkeypatch, posthog_events):
    _configure(monkeypatch, "handoff")
    headers = {"X-Treg-Call-Id": new_sponsored_call_id(), "X-Treg-Route-Stopped": "free_call_max"}
    stub_mcp_calls(monkeypatch, lambda _: httpx.Response(200, headers=headers, json={"rows": []}))
    async with paired_mcp_session() as client:
        out = await _call_tool(client, "call", {"endpoint_id": f"{DIRECT}:free", "params": {"q": "x"}}, clients.headers["X-Treg-Token"])
    assert "hint" not in out and not await posthog_events(EVENT)


@pytest.mark.parametrize("arm", ["control", "handoff"])
async def test_free_handoff_preserves_review_hint(clients, monkeypatch, posthog_events, arm):
    _configure(monkeypatch, arm)
    review = "Review is pending."
    headers = {"X-Treg-Error": "1", "X-Treg-Error-Code": "sponsored_over_cap", "X-Treg-Review-Pending-Text": review}
    out = await _call(clients, monkeypatch, "call", 400, headers, {"detail": {"error": "sponsored_over_cap"}})
    assert out["hint"].startswith(review) and ("approval" in out["hint"]) is (arm == "handoff")
    event, = await posthog_events(EVENT)
    assert event["properties"]["hint_shown"] is (arm == "handoff")


@pytest.mark.parametrize("arm", [None, "control", "handoff"])
@pytest.mark.parametrize("mode", ["answer", "used_up", "paused"])
async def test_catalog_handoff(clients, sponsor, monkeypatch, posthog_events, arm, mode):
    _configure(monkeypatch, arm)
    sponsor["mode"] = mode
    token = clients.headers["X-Treg-Token"]
    async with paired_mcp_session() as client:
        search = await _call_tool(client, "catalog_search", {"query": "", "free": True}, token)
        get = await _call_tool(client, "catalog_get", {"endpoint_id": JOB}, token)
    note = search["daily_free_note"]
    hints = " ".join(get["hints"])
    assert json.loads(get["call_template"])["endpoint_id"] == (f"{JOB}:free" if mode == "answer" else JOB)
    if arm == "handoff":
        for text in (note, hints):
            assert "ask the user once" in text.lower() and "without :free" in text
        assert "call it without :free" not in get["daily_free"] and "leave out :free" not in get["daily_free"]
        if mode == "paused":
            assert "paused" in note.lower() and "UTC" in get["daily_free"]
    else:
        assert "ask the user once" not in (note + hints).lower()
        if mode == "answer":
            assert note == mcp._DAILY_FREE_NOTE and "call the same id without :free" in hints
        elif mode == "used_up":
            assert note == mcp._DAILY_FREE_USED_UP_NOTE and "try endpoint_id" in hints
    for name in ("catalog_search_called", "catalog_get_called"):
        event, = await posthog_events(name)
        assert event["properties"].get("exp_mcp_free_handoff") == arm
    assert not await posthog_events(EVENT)
