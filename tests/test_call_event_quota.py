"""Which `tool_called` events reach PostHog in full, and which are sampled and weighted."""
import asyncio
import os
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import urlsplit
from uuid import uuid4

import pytest

from treg import analytics
from treg.config import get_settings
from treg.infra import call_event_quota as quota
from treg.infra import kv


@pytest.fixture
def small_quota(monkeypatch):
    monkeypatch.setattr(get_settings(), "tool_called_full_limit", 3)
    monkeypatch.setattr(get_settings(), "tool_called_sample_percent", 0.0)
    monkeypatch.setattr(quota, "SESSION_FIRST", 1)


def _call(user="a@b.c", team="acme", **props):
    analytics.capture(user, "tool_called", {"team": team, "outcome": "ok", **props}, groups={"team": team})


async def test_calls_past_the_users_daily_quota_are_sampled_and_weighted(posthog_events, small_quota, monkeypatch):
    monkeypatch.setattr(get_settings(), "tool_called_sample_percent", 10.0)
    draws = iter([0.05, 0.5, 0.5])
    monkeypatch.setattr(analytics.random, "random", lambda: next(draws))
    for n in range(6):
        _call(n=n)
    sent = await posthog_events()
    assert [(e["properties"]["n"], e["properties"]["sample_weight"]) for e in sent] == [
        (0, 1.0), (1, 1.0), (2, 1.0), (3, 10.0)]


async def test_a_routed_calls_attempts_are_kept_or_dropped_together(posthog_events, small_quota, monkeypatch):
    monkeypatch.setattr(get_settings(), "tool_called_full_limit", 0)
    monkeypatch.setattr(get_settings(), "tool_called_sample_percent", 50.0)
    for attempt in range(3):
        for n in range(40):
            _call(call_ref=f"call{n}:r{attempt}")
        await analytics.drain()
    sent = [e["properties"]["call_ref"].split(":")[0] for e in await posthog_events()]
    assert 0 < len(set(sent)) < 40
    assert {sent.count(call) for call in sent} == {3}


async def test_the_quota_spans_batches_and_is_per_user_in_a_team(posthog_events, small_quota):
    for n in range(4):
        _call(n=n)
        await analytics.drain()
    _call(user="other@b.c", n=10)
    _call(team="second", n=11)
    assert [e["properties"]["n"] for e in await posthog_events()] == [0, 1, 2, 10, 11]


async def test_tregs_own_failures_are_sent_in_full_and_spend_no_quota(posthog_events, small_quota):
    for _ in range(5):
        _call(outcome="gateway_failed")
    for n in range(4):
        _call(n=n)
    sent = [e["properties"] for e in await posthog_events()]
    assert [p["outcome"] for p in sent].count("gateway_failed") == 5
    assert [p["n"] for p in sent if "n" in p] == [0, 1, 2]


@pytest.mark.parametrize("caller", [{"session": "s1"}, {"mcp_caller": "m1"}])
async def test_a_search_restarts_its_sessions_quota(posthog_events, small_quota, caller):
    for n in range(4):
        _call(n=n)  # the user's daily quota is spent
    _call(n=10, **caller)
    _call(n=11, **caller)  # a session that has not searched keeps only its first call
    await analytics.drain()
    quota.searched(caller)
    await asyncio.gather(*quota._restarts)
    for n in range(20, 24):
        _call(n=n, **caller)
    _call(n=30, session="another")
    _call(n=31, session="another")
    assert [e["properties"]["n"] for e in await posthog_events()] == [0, 1, 2, 10, 20, 21, 22, 30]


async def test_an_unreachable_store_samples_until_it_answers_again(posthog_events, small_quota, monkeypatch):
    store = kv.LocalStore()
    monkeypatch.setattr(kv, "_store", store)
    with monkeypatch.context() as outage:
        outage.setattr(store, "count_call_events", AsyncMock(return_value=None))
        _call(n=0)
        assert await posthog_events() == []
    _call(n=1)
    assert [e["properties"]["n"] for e in await posthog_events()] == [1]


async def test_a_full_sample_percent_never_asks_the_store(posthog_events, monkeypatch):
    monkeypatch.setattr(get_settings(), "tool_called_sample_percent", 100.0)
    monkeypatch.setattr(kv, "_store", SimpleNamespace())
    _call()
    quota.searched({"session": "s1"})
    (sent,) = await posthog_events()
    assert sent["properties"]["sample_weight"] == 1.0


async def test_a_cli_search_keeps_the_calls_it_leads_to(clients, posthog_events, small_quota):
    headers = {"X-Treg-Client-Version": "1.0.0", "X-Treg-Session": "0123456789abcdef"}

    made = await clients.post("/tools", json={"name": "echo", "base_url": "http://upstream"})
    assert made.status_code in (200, 201), made.text

    async def use(times):
        for _ in range(times):
            assert (await clients.get("/call/echo/ok", headers=headers)).status_code == 200
        return len(await posthog_events())

    assert await use(6) == 3
    assert (await clients.get("/catalog/search", params={"q": "email"}, headers=headers)).status_code == 200
    assert await use(6) == 6, "three more: the search gave its session a new quota"


@pytest.mark.parametrize("make", ["local", "redis"])
async def test_the_stores_count_alike(make):
    prefix = f"treg-test:call-events:{uuid4().hex}"
    user, session = f"{prefix}:u", f"{prefix}:s"
    if make == "redis":
        url = os.environ.get("TREG_TEST_KV_URL")
        if not url:
            pytest.skip("requires disposable loopback Redis via TREG_TEST_KV_URL")
        assert urlsplit(url).hostname in {"127.0.0.1", "localhost", "::1"}, "local Redis only"
        store = kv.RedisStore(url)
    else:
        store = kv.LocalStore()

    async def count(users, sessions):
        return await store.count_call_events(users, sessions, user_ttl_s=60, session_start=5, session_ttl_s=60)

    try:
        assert await count({}, {}) == {}
        assert await count({user: 2}, {session: 1}) == {user: 2, session: 6}
        assert await count({user: 3}, {session: 2}) == {user: 5, session: 8}
        await store.restart_call_events(session, 60)
        assert await count({}, {session: 2}) == {session: 2}
        if make == "redis":
            assert 0 < await store._client.ttl(user) <= 60 and 0 < await store._client.ttl(session) <= 60
    finally:
        if make == "redis":
            await store._client.delete(user, session)
            await store.aclose()
