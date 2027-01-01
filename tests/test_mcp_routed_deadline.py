"""The team MCP email finder's foreground wait and its anonymous rollout event."""

from __future__ import annotations

import asyncio
import hashlib
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from pydantic import ValidationError
from sqlalchemy import select

from conftest import stub_mcp_calls
from test_marketplace_call import platform_on as platform_on
from test_mcp_directory import _call_tool, paired_mcp_session
from test_route_verify import TOMBA_FIND_PRICE, _relay, verifiers_on as verifiers_on
from test_routing import _relay_by_provider
from treg import mcp
from treg.application.call import async_bridge, keyslots, route, service
from treg.config import Settings, get_settings
from treg.domain.catalog import store as catalog_store
from treg.domain.identity import mcp_oauth
from treg.infra.db import session_maker
from treg.models import AsyncTaskRecord, CallTask, Hold, LedgerEntry

EVENT = "mcp_routed_deadline"
FIND = "treg.people.email.find"
BODY = {"full_name": "Jane Example", "domain": "example.com"}
ARGS = {"endpoint_id": FIND, "body": BODY, "headers": {"X-Treg-Route-Prefer": "hunter,wiza"}}
MISS = (200, {"data": {"email": None, "score": None}})
QUEUED = (200, {"data": {"id": 654, "status": "queued"}})
PROCESSING = (200, {"data": {"id": 654, "status": "resolving"}})
FINISHED = (200, {"data": {"id": 654, "status": "finished", "name": "Jane Example",
                          "email": "jane@example.com", "email_status": "valid",
                          "credits": {"api_credits": {"total": 2}}}})


def _rate(token, arm):
    digest = hashlib.sha256(f"email-deadline:{mcp._mcp_caller_id(token)}".encode()).digest()
    bucket = int.from_bytes(digest[:8], "big") / 2**64
    return {"off": 0, "treatment": 1, "control": bucket * 0.75, "unenrolled": bucket / 3}[arm]


def test_settings_and_stable_independent_arms(monkeypatch):
    assert Settings.model_fields["mcp_email_deadline_rate"].default == 0
    assert Settings.model_fields["mcp_email_deadline_s"].default == 55
    for overrides in ({"mcp_email_deadline_rate": -0.1}, {"mcp_email_deadline_rate": 1.1},
                      {"mcp_email_deadline_s": 0.9}, {"mcp_email_deadline_s": 60.1}):
        with pytest.raises(ValidationError):
            Settings(**overrides)
    tokens = [mcp_oauth.make_access_token(user_id=9, org_id=6, audience=mcp_oauth.mcp_resource_url(),
                                         scope="treg:call", ttl=ttl) for ttl in (300, 900)]
    assert tokens[0] != tokens[1]
    for arm in ("off", "treatment", "control", "unenrolled"):
        monkeypatch.setattr(get_settings(), "mcp_email_deadline_rate", _rate(tokens[0], arm))
        assert [mcp._email_deadline_arm(token) for token in tokens] == [arm, arm]

    monkeypatch.setattr(get_settings(), "mcp_email_deadline_rate", 0.5)
    monkeypatch.setattr(mcp, "_mcp_caller_id", lambda token: token)
    assert any(mcp._email_deadline_arm(str(i)) != mcp._caller_arm(str(i), 0.5, "other-salt") for i in range(10))
    monkeypatch.setattr(mcp, "_mcp_caller_id", lambda _: pytest.fail("unexpected caller lookup"))
    assert mcp._email_deadline_arm("") == "off"
    monkeypatch.setattr(get_settings(), "mcp_email_deadline_rate", 0)
    assert mcp._email_deadline_arm("token") == "off"


@pytest.fixture
def providers(monkeypatch):
    monkeypatch.setenv("TREG_PLATFORM_PROVIDERS", "hunter,wiza")
    for provider in ("HUNTER", "WIZA"):
        monkeypatch.setenv(f"TREG_PLATFORM_KEY_{provider}", f"PLATFORM-{provider}")
    get_settings.cache_clear()
    monkeypatch.setattr(keyslots, "rate_bucket", lambda *_: None)
    monkeypatch.setitem(catalog_store.load().by_id["wiza.people.email.find"]["async"], "interval", 10)
    yield
    get_settings.cache_clear()


@pytest.fixture
def clock(monkeypatch):
    """Advance routed time and bridge sleeps without changing the event loop's cancellation clock."""
    clock = SimpleNamespace(now=100.0)
    clock.monotonic = lambda: clock.now

    async def sleep(seconds):
        clock.now += seconds

    monkeypatch.setattr(route, "time", clock)
    monkeypatch.setattr(async_bridge, "time", clock)
    monkeypatch.setattr(async_bridge, "asyncio", SimpleNamespace(sleep=sleep, CancelledError=asyncio.CancelledError))
    monkeypatch.setattr(service, "_now_ms", lambda: int(clock.now * 1000))
    clock.wait = AsyncMock(wraps=async_bridge.await_terminal)
    monkeypatch.setattr(async_bridge, "await_terminal", clock.wait)
    return clock


@pytest.mark.parametrize("arm,submission_s,wait_s,polls", [
    ("off", 0, 60, 6), ("unenrolled", 0, 60, 6), ("control", 0, 60, 6),
    ("treatment", 0, 15, 2), ("treatment", 16, 0, 0),
])
async def test_pending_keeps_the_task_and_hold(clients, providers, clock, posthog_events, monkeypatch,
                                               arm, submission_s, wait_s, polls):
    token = clients.headers["X-Treg-Token"]
    monkeypatch.setattr(get_settings(), "mcp_email_deadline_rate", _rate(token, arm))
    monkeypatch.setattr(get_settings(), "route_child_timeout_s", 90)
    seen = []
    scripted = _relay_by_provider({"hunter": [MISS], "wiza": [QUEUED] + [PROCESSING] * polls + [FINISHED]}, seen)

    async def relay(*args, **kwargs):
        answer = await scripted(*args, **kwargs)
        if seen[-1][0] == "hunter":
            clock.now += 40
        elif seen[-1][1] == "POST":
            clock.now += submission_s
        return answer

    monkeypatch.setattr(service, "relay", relay)
    health = Mock()
    monkeypatch.setattr(route.route_health, "note", health)
    bounded = AsyncMock(wraps=route._bounded)
    monkeypatch.setattr(route, "_bounded", bounded)
    args = {**ARGS, "idempotency_key": "pending-once"}
    async with paired_mcp_session() as client:
        start = asyncio.get_running_loop().time()
        out = await _call_tool(client, "call", args, token, path="/mcp/")
        assert out["status"] == 202, out
        assert out["async_task"]["task_id"] == out["body"]["_treg"]["async"]["task_id"] == "654"
        assert out["hint"] == "Pending: do not treat empty output as a miss. " + out["async_task"]["hint"]
        assert f"task_status(call_id={out['call_id']!r}, wait_seconds=25)" in out["hint"]
        assert out["reserved_usd"] > 0 and "cost_usd" not in out
        assert [s[:2] for s in seen] == [("hunter", "GET"), ("wiza", "POST")] + [("wiza", "GET")] * polls
        clock.wait.assert_awaited_once()
        assert clock.wait.await_args.kwargs["timeout_s"] == wait_s
        sync, read, submit, submit_read = [call.args[0] for call in bounded.await_args_list]
        assert sync == read and sync >= start + 90
        assert submit is submit_read is None
        assert health.call_count == 2 and not any(c.kwargs["failed"] for c in health.call_args_list)
        parent, child = out["call_id"], out["body"]["_treg"]["call_ref"]
        async with session_maker() as db:
            task = await db.get(AsyncTaskRecord, child)
            assert task.status == "pending" and task.task_id == "654"
            assert (await db.get(CallTask, parent)).task_id == task.task_id
            assert (await db.get(Hold, child)).amount_micro == task.reserved_micro > 0
        replay = await _call_tool(client, "call", args, token, path="/mcp/")
        assert replay["replayed"] and replay["call_id"] == parent
        assert "stored answer" in replay["hint"]
        done = await _call_tool(client, "task_status", {"call_id": parent}, token, path="/mcp/")
        assert done["state"] == "succeeded", done
        assert len(seen) == 3 + polls
        async with session_maker() as db:
            assert (await db.get(AsyncTaskRecord, child)).status == "settled"
            assert await db.get(Hold, child) is None

    events = await posthog_events(EVENT)
    if arm in ("off", "unenrolled"):
        assert events == []
        return
    [event] = events
    props = event["properties"]
    expected = {"arm": arm, "endpoint_id": FIND, "budget_s": 55 if arm == "treatment" else None,
                "status_code": 202, "attempts": 2, "async_polls": polls, "budget_exhausted": arm == "treatment",
                "served_by": "wiza.people.email.find", "final_async_polls": polls, "async_skipped_budget": 0,
                "check_pending": False, "check_reason": None,
                "route_outcome": "pending", "hit": None}
    assert {key: props[key] for key in expected} == expected
    assert isinstance(props["elapsed_ms"], int) and props["elapsed_ms"] >= 0
    for private in (token, parent, child, BODY["full_name"], BODY["domain"], "call_ref", "call_id", "task_id", "pending-once"):
        assert private not in json.dumps(event)


@pytest.mark.parametrize("kind", ["review", "feedback"])
async def test_routed_pending_blocks_invites(clients, monkeypatch, posthog_events, kind):
    headers = {"X-Treg-Call-Id": "parent", "X-Treg-Route-Outcome": "pending", "X-Treg-Hint": kind,
               "X-Treg-Served-By": "wiza.people.email.find", "X-Treg-Async": json.dumps({"task_id": "child"})}
    stub_mcp_calls(monkeypatch, lambda _: httpx.Response(202, json={}, headers=headers))
    async with paired_mcp_session() as client:
        out = await _call_tool(client, "call", ARGS, clients.headers["X-Treg-Token"], path="/mcp/")
    assert out["hint"] == "Pending: do not treat empty output as a miss. " + out["async_task"]["hint"]
    [event] = await posthog_events("mcp_hint_rendered")
    assert event["properties"]["reason"] == "blocked_hint"


@pytest.mark.parametrize("elapsed,answer,outcome", [
    (55, MISS, "miss"),
    (54.99, (200, {"data": {"email": "jane@other.example", "score": 90}}), "weak"),
    (55, (429, {"error": "Too Many Requests"}, {"Retry-After": "7"}), None),
])
async def test_no_async_fallback_without_time_for_a_poll(
    clients, providers, clock, posthog_events, monkeypatch, elapsed, answer, outcome,
):
    monkeypatch.setattr(get_settings(), "mcp_email_deadline_rate", 1)
    seen = []
    scripted = _relay_by_provider({"hunter": [answer], "wiza": [QUEUED]}, seen)

    async def relay(*args, **kwargs):
        response = await scripted(*args, **kwargs)
        clock.now += elapsed
        return response

    monkeypatch.setattr(service, "relay", relay)
    headers = {**ARGS["headers"], "X-Treg-Route-Domain-Match": "strict"}
    async with paired_mcp_session() as client:
        out = await _call_tool(client, "call", {**ARGS, "headers": headers},
                               clients.headers["X-Treg-Token"], path="/mcp/")
    assert [s[0] for s in seen] == ["hunter"]
    clock.wait.assert_not_awaited()
    if outcome is None:
        meta = out["body"]["detail"]
        assert out["status"] == 429 and meta["error"] == "provider_rate_limited"
    else:
        meta = out["body"]["_treg"]
        assert out["status"] == 200 and meta["outcome"] == outcome
    assert "stopped_at_max_hops" not in meta and "capped" not in meta
    assert meta["tried"][-1] == {"endpoint_id": "wiza.people.email.find", "provider": "wiza", "outcome": "skipped",
                                 "status": None, "charged_micro": 0, "detail": "async wait budget exhausted"}
    [event] = await posthog_events(EVENT)
    props = event["properties"]
    assert props["budget_exhausted"] is True and props["async_skipped_budget"] == 1
    assert props["attempts"] == 1 and props["served_by"] == meta.get("served_by")


async def test_first_async_candidate_still_runs_when_budget_is_exhausted(clients, providers, clock, monkeypatch):
    monkeypatch.setattr(get_settings(), "mcp_email_deadline_rate", 1)
    monkeypatch.setattr(get_settings(), "platform_providers", "wiza")
    run_routed = route.run_routed

    async def delayed(*args, **kwargs):
        clock.now += 55
        return await run_routed(*args, **kwargs)

    monkeypatch.setattr(route, "run_routed", delayed)
    seen = []
    monkeypatch.setattr(service, "relay", _relay_by_provider({"wiza": [QUEUED]}, seen))
    async with paired_mcp_session() as client:
        out = await _call_tool(client, "call", ARGS, clients.headers["X-Treg-Token"], path="/mcp/")
    assert out["status"] == 202 and [s[:2] for s in seen] == [("wiza", "POST")]
    assert clock.wait.await_args.kwargs["timeout_s"] == 0


async def test_final_async_polls_exclude_earlier_providers(clients, providers, clock, posthog_events, monkeypatch):
    monkeypatch.setattr(get_settings(), "mcp_email_deadline_rate", 1)
    monkeypatch.setattr(get_settings(), "platform_providers", "enrow,wiza")
    monkeypatch.setattr(get_settings(), "platform_key_enrow", "PLATFORM-ENROW")
    seen = []
    monkeypatch.setattr(service, "relay", _relay_by_provider({
        "enrow": [(200, {"id": "first-task"}), (200, {"qualification": "invalid", "credits_used": 0})],
        "wiza": [QUEUED, PROCESSING, FINISHED]}, seen))
    args = {**ARGS, "headers": {"X-Treg-Route-Prefer": "enrow,wiza"}}
    async with paired_mcp_session() as client:
        out = await _call_tool(client, "call", args, clients.headers["X-Treg-Token"], path="/mcp/")
    assert out["status"] == 200 and [s[0] for s in seen] == ["enrow"] * 2 + ["wiza"] * 3
    [event] = await posthog_events(EVENT)
    props = event["properties"]
    assert props["served_by"] == "wiza.people.email.find"
    assert props["async_polls"] == 3 and props["final_async_polls"] == 2
    for private in ("first-task", "jane@example.com", out["call_id"], "task_id", "call_id", "call_ref"):
        assert private not in json.dumps(event)


async def test_a_poll_started_in_budget_finishes_and_settles(clients, providers, clock, posthog_events, monkeypatch):
    monkeypatch.setattr(get_settings(), "mcp_email_deadline_rate", 1)
    monkeypatch.setattr(get_settings(), "mcp_email_deadline_s", 12)
    seen = []
    scripted = _relay_by_provider({"wiza": [QUEUED, FINISHED]}, seen)

    async def relay(*args, **kwargs):
        answer = await scripted(*args, **kwargs)
        if seen[-1][1] == "GET":
            clock.now += 5
        return answer

    monkeypatch.setattr(service, "relay", relay)
    async with paired_mcp_session() as client:
        out = await _call_tool(client, "call", {**ARGS, "headers": {"X-Treg-Route-Prefer": "wiza"}},
                               clients.headers["X-Treg-Token"], path="/mcp/")
    assert out["status"] == 200 and out["body"]["output"]["email"] == "jane@example.com"
    assert clock.wait.await_args.kwargs["timeout_s"] == 12 and clock.now == 115
    [event] = await posthog_events(EVENT)
    props = event["properties"]
    assert props["hit"] is True and props["route_outcome"] == "hit"
    assert props["async_polls"] == props["attempts"] == 1 and props["budget_exhausted"] is False
    assert props["budget_s"] == 12 and out["cost_usd"] > 0


async def test_other_surfaces_and_variants_are_not_enrolled(clients, monkeypatch, posthog_events):
    monkeypatch.setattr(get_settings(), "mcp_email_deadline_rate", 1)
    monkeypatch.setattr(mcp, "_email_deadline_arm", lambda _: pytest.fail("ineligible call bucketed"))
    seen = stub_mcp_calls(monkeypatch, lambda _: httpx.Response(200, json={}))
    async with paired_mcp_session() as client:
        for endpoint, tool, path in ((FIND + ":free", "call", "/mcp/"), (FIND + ":flash", "call", "/mcp/"),
                                     ("treg.people.phone.find", "call", "/mcp/"), (FIND, "call_media", "/mcp/"),
                                     (FIND + ":flash", "call", "/mcp/v2/")):
            out = await _call_tool(client, tool, {"endpoint_id": endpoint, "body": BODY},
                                   clients.headers["X-Treg-Token"], path=path)
            assert out["status"] == 200, out
    assert len(seen) == 5 and await posthog_events(EVENT) == []


async def test_every_way_of_asking_for_the_default_order_is_enrolled_and_flash_is_not(clients, monkeypatch):
    monkeypatch.setattr(get_settings(), "mcp_email_deadline_rate", 1)
    bucketed = []
    monkeypatch.setattr(mcp, "_email_deadline_arm", lambda token: bucketed.append(token) or "off")
    stub_mcp_calls(monkeypatch, lambda _: httpx.Response(200, json={}))
    async with paired_mcp_session() as client:
        for endpoint, headers, enrolled in ((FIND, {}, True), (FIND + ":pro", {}, True),
                                            (FIND, {"X-Treg-Route": "pro"}, True),
                                            (FIND, {"X-Treg-Route": "flash"}, False),
                                            (FIND + ":flash", {}, False)):
            before = len(bucketed)
            out = await _call_tool(client, "call", {"endpoint_id": endpoint, "body": BODY, "headers": headers},
                                   clients.headers["X-Treg-Token"], path="/mcp/")
            assert out["status"] == 200, out
            assert (len(bucketed) > before) is enrolled, (endpoint, headers)


async def test_http_keeps_the_full_wait(clients, providers, clock, posthog_events, monkeypatch):
    monkeypatch.setattr(get_settings(), "mcp_email_deadline_rate", 1)
    monkeypatch.setattr(service, "relay", _relay_by_provider({"wiza": [QUEUED, FINISHED]}, []))
    result = await clients.post(f"/call/{FIND}", json=BODY, headers={"X-Treg-Route-Prefer": "wiza"})
    assert result.status_code == 200
    assert clock.wait.await_args.kwargs["timeout_s"] == 60
    assert await posthog_events(EVENT) == []


@pytest.mark.parametrize("answer,status,route_outcome,hit", [
    (MISS, 200, "miss", False), ((500, {"error": "private-provider-message"}), 502, None, None),
])
async def test_attempts_exclude_skips_on_miss_and_failure(
    clients, providers, clock, posthog_events, monkeypatch, answer, status, route_outcome, hit,
):
    monkeypatch.setattr(get_settings(), "mcp_email_deadline_rate", 1)
    monkeypatch.setattr(service, "relay", _relay_by_provider({"hunter": [answer]}, []))
    headers = {"X-Treg-Route-Prefer": "wiza,hunter", "X-Treg-Route-Verify": "true"}
    args = {**ARGS, "headers": headers, "max_cost_usd": 0.04}
    async with paired_mcp_session() as client:
        out = await _call_tool(client, "call", args, clients.headers["X-Treg-Token"], path="/mcp/")
    assert out["status"] == status, out
    tried = out["body"]["_treg" if status == 200 else "detail"]["tried"]
    assert len(tried) == 2 and tried[0]["outcome"] == "skipped"
    clock.wait.assert_not_awaited()
    [event] = await posthog_events(EVENT)
    props = event["properties"]
    assert props["route_outcome"] == route_outcome and props["hit"] is hit
    assert props["check_reason"] == ("no_hit" if status == 200 else None)
    assert props["attempts"] == 1 and props["async_polls"] == 0 and not props["budget_exhausted"]
    assert "private-provider-message" not in json.dumps(event)


@pytest.mark.parametrize("verify,find_s", [("strict", 55), ("true", 40)])
async def test_nested_check_uses_the_root_start(clients, verifiers_on, clock, monkeypatch, posthog_events, verify, find_s):
    monkeypatch.setattr(get_settings(), "mcp_email_deadline_rate", 1)
    hit = (200, {"data": {"email": "jane@example.com", "score": 90, "verification": {"status": "accept_all"}}})
    verifying = (200, {"id": "check-1", "status": "verifying", "try_again_at": 1})
    seen = []
    scripted = _relay({"tomba": [hit], "bounceban": [verifying]}, seen)

    async def relay(*args, **kwargs):
        response = await scripted(*args, **kwargs)
        clock.now += find_s if seen[-1] == "tomba" else 16
        return response

    monkeypatch.setattr(service, "relay", relay)
    async with paired_mcp_session() as client:
        headers = {"X-Treg-Route-Prefer": "tomba", "X-Treg-Route-Verify": verify}
        out = await _call_tool(client, "call", {**ARGS, "headers": headers},
                               clients.headers["X-Treg-Token"], path="/mcp/")
    assert out["status"] == 200 and out["body"]["output"]["email"] == "jane@example.com"
    assert out["body"]["output"]["verified"] is False
    meta = out["body"]["_treg"]
    assert meta["advice"] == catalog_store.load().contracts["people.email.find"].advice_unverified
    assert meta["charged_micro"] == TOMBA_FIND_PRICE
    verification = meta["verification"]
    pending = find_s < 55
    if pending:
        assert seen == ["tomba", "bounceban"] and clock.wait.await_args.kwargs["timeout_s"] == 0
        assert verification["checked"] is True and verification["pending"] is True
        assert verification["verdict"] == "unknown"
    else:
        assert seen == ["tomba"]
        clock.wait.assert_not_awaited()
        assert verification == {"checked": False, "verdict": "unknown", "served_by": None,
                                "cost_micro": 0, "reason": "budget_exhausted"}
        async with session_maker() as db:
            assert not (await db.execute(select(Hold))).first()
            assert not (await db.execute(select(LedgerEntry).where(LedgerEntry.call_id.like("%:v%")))).first()
    [event] = await posthog_events(EVENT)
    props = event["properties"]
    assert props["attempts"] == 1 and props["hit"] is True
    assert props["async_polls"] == 0 and props["budget_exhausted"] is True
    assert props["check_pending"] is pending and props["check_reason"] == verification.get("reason")
    assert "check-1" not in json.dumps(event)


@pytest.mark.parametrize("wait_s,final_body,expected_pending", [
    (20, (200, {"id": "check-1", "status": "success", "result": "deliverable"}), False),
    (30, (200, {"id": "check-1", "status": "success", "result": "deliverable"}), False),
    (20, (200, {"id": "check-1", "status": "verifying", "try_again_at": 1}), True),
])
async def test_nested_check_polls_once_at_deadline_when_budget_is_within_interval(
    clients, verifiers_on, clock, monkeypatch, posthog_events, wait_s, final_body, expected_pending,
):
    monkeypatch.setattr(get_settings(), "mcp_email_deadline_rate", 1)
    hit = (200, {"data": {"email": "jane@example.com", "score": 99, "verification": {"status": "valid"}}})
    verifying = (200, {"id": "check-1", "status": "verifying", "try_again_at": 1})
    seen = []
    monkeypatch.setattr(service, "relay", _relay({"tomba": [hit], "bounceban": [verifying, final_body]}, seen))
    run_routed = route.run_routed

    async def delayed(parent, *args, **kwargs):
        if parent.routed_root is None:
            clock.now += 55 - wait_s
        return await run_routed(parent, *args, **kwargs)

    monkeypatch.setattr(route, "run_routed", delayed)
    async with paired_mcp_session() as client:
        headers = {"X-Treg-Route-Prefer": "tomba", "X-Treg-Route-Verify": "true"}
        out = await _call_tool(client, "call", {**ARGS, "headers": headers},
                               clients.headers["X-Treg-Token"], path="/mcp/")
    assert out["status"] == 200
    assert seen == ["tomba", "bounceban", "bounceban"]
    assert clock.wait.await_args.kwargs["timeout_s"] == wait_s
    verification = out["body"]["_treg"]["verification"]
    assert bool(verification.get("pending")) is expected_pending
    if not expected_pending:
        assert verification["checked"] is True and verification["verdict"] == "valid"
    [event] = await posthog_events(EVENT)
    props = event["properties"]
    assert props["async_polls"] == 1 and props["budget_exhausted"] is expected_pending
    assert props["final_async_polls"] == 0 and props["check_pending"] is expected_pending
