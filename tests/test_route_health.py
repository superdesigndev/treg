"""Routed child guards: short-window health, the per-child time bound, and the incomplete miss."""

from __future__ import annotations

import asyncio
import time

import pytest
from sqlmodel import select

from treg.application.call import route_health
from treg.application.call import service as call_service
from treg.config import get_settings
from treg.domain.catalog.routing import health as rules
from treg.domain.catalog.routing.plan import Candidate, rank
from treg.infra import kv
from treg.infra.db import session_maker
from treg.infra.upstream import relay as relay_module
from treg.models import Hold

from test_marketplace_call import _balance, platform_on  # noqa: F401
from test_routing import _relay_by_provider, enrichment_on  # noqa: F401

ROUTED = "treg.people.email.verify"
LEADMAGIC = "leadmagic.people.email.verify"
TOMBA = "tomba.people.email.verify"
TOMBA_MISS = (200, {"data": {"email": {"status": None, "score": None}}})
HEADERS = {"X-Treg-Route-Prefer": "leadmagic,tomba", "X-Treg-Route-Exclude": "hunter"}


# ---- pure ------------------------------------------------------------------------------------

def test_verdict_needs_enough_calls_then_reads_failures_before_slowness():
    t = rules.Thresholds(min_calls=4, fail_pct=50, slow_pct=50)
    assert rules.verdict(rules.Tally(3, 3, 0), t) == rules.OK          # too few to judge
    assert rules.verdict(rules.Tally(4, 2, 0), t) == rules.FAILING
    assert rules.verdict(rules.Tally(4, 1, 2), t) == rules.SLOW
    assert rules.verdict(rules.Tally(4, 1, 1), t) == rules.OK


def test_failed_status_is_a_provider_fault_never_a_capacity_or_caller_answer():
    assert all(rules.failed_status(s) for s in (500, 502, 503, 504, 405, 408, 410))
    assert not any(rules.failed_status(s) for s in (None, 200, 400, 401, 404, 402, 429))


def test_child_timeout_is_the_floor_or_twice_p95_never_past_the_relay():
    assert rules.child_timeout_s(30, 180, None) == 30
    assert rules.child_timeout_s(30, 180, 10_000) == 30
    assert rules.child_timeout_s(30, 180, 40_000) == 80
    assert rules.child_timeout_s(30, 180, 400_000) == 180
    assert rules.child_timeout_s(0, 180, 40_000) is None


def _cand(provider: str, tier: str = "platform", health: str = "ok", price: int = 1000) -> Candidate:
    return Candidate(endpoint={"id": f"{provider}.x", "provider": provider, "cost": {"type": "per_call"}},
                     adapter=None, variant=("email",), tier=tier, price_micro=price, hit_rate=0.5,
                     ok_rate=None, p50_ms=None, last_ok_days=None, health=health)


def test_rank_asks_slow_and_failing_children_after_healthy_ones_of_their_tier():
    ranked = rank([_cand("a", health="failing", price=1), _cand("b", health="slow", price=2),
                   _cand("c", price=3), _cand("own", tier="credential", price=0)])
    assert [c.endpoint["provider"] for c in ranked] == ["own", "c", "b", "a"]
    # the caller's own prefer order still stands
    ranked = rank([_cand("a", health="slow"), _cand("c")], prefer=["a"], caller_prefer=True)
    assert [c.endpoint["provider"] for c in ranked] == ["a", "c"]


async def test_local_store_sums_the_window_and_forgets_older_buckets():
    store = kv.LocalStore()
    await store.note_route_health("e", 10, failed=True, slow=False, ttl_s=60)
    await store.note_route_health("e", 11, failed=False, slow=True, ttl_s=60)
    await store.note_route_health("e", 5, failed=True, slow=False, ttl_s=60)
    assert (await store.read_route_health(["e", "f"], [10, 11])) == {"e": (2, 1, 1), "f": (0, 0, 0)}


async def test_a_childs_failures_age_out_of_the_window(monkeypatch):
    for _ in range(3):
        route_health.note(LEADMAGIC, failed=True, slow=False)
    await asyncio.sleep(0)   # the background store writes
    route_health.reset()
    assert (await route_health.read([LEADMAGIC]))[LEADMAGIC].failed == 3
    later = time.time() + 2 * get_settings().route_health_window_s
    monkeypatch.setattr(route_health.time, "time", lambda: later)
    route_health.reset()
    assert (await route_health.read([LEADMAGIC]))[LEADMAGIC] == rules.Tally()


# ---- routed calls ----------------------------------------------------------------------------

def _hanging_relay(hang: str, answers: dict, seen: list):
    """`hang`'s request leaves (ON_SEND) and never answers; every other provider is scripted."""
    scripted = _relay_by_provider(answers, seen)

    async def _relay(request, upstream_url, *args, **kwargs):
        if hang in upstream_url:
            seen.append((hang,))
            if (on_send := relay_module.ON_SEND.get()) is not None:
                on_send()
            await asyncio.sleep(3600)
        return await scripted(request, upstream_url, *args, **kwargs)
    return _relay


async def _no_holds():
    async with session_maker() as db:
        assert (await db.execute(select(Hold))).scalars().all() == []


@pytest.fixture
def child_bound(monkeypatch):
    monkeypatch.setenv("TREG_ROUTE_CHILD_TIMEOUT_S", "0.3")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


async def test_a_hanging_child_costs_its_bound_not_the_relay_timeout(clients, enrichment_on, child_bound,
                                                                      monkeypatch):
    seen = []
    monkeypatch.setattr(call_service, "relay", _hanging_relay("leadmagic", {"tomba": [TOMBA_MISS]}, seen))
    before = await _balance(clients)
    started = time.monotonic()
    r = await clients.post(f"/call/{ROUTED}", json={"email": "a@example.com"}, headers=HEADERS)
    assert time.monotonic() - started < 10
    assert r.status_code == 200, r.text
    doc = r.json()["_treg"]
    hung = doc["tried"][0]
    assert (hung["provider"], hung["outcome"], hung["status"], hung["charged_micro"]) == ("leadmagic", "error", 504, 0)
    assert "no answer within 0.3 s" in hung["detail"]
    assert doc["outcome"] == "miss" and doc["incomplete"] is True
    assert before - await _balance(clients) == doc["charged_micro"] == doc["tried"][1]["charged_micro"]
    await _no_holds()
    assert (await route_health.read([LEADMAGIC]))[LEADMAGIC].failed == 1


@pytest.fixture
def quick_trip(monkeypatch):
    monkeypatch.setenv("TREG_ROUTE_HEALTH_MIN_CALLS", "2")
    monkeypatch.setenv("TREG_ROUTE_HEALTH_PROBE_S", "3600")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def _fail(endpoint_id: str, n: int = 2) -> None:
    for _ in range(n):
        route_health.note(endpoint_id, failed=True, slow=False)


async def test_a_failing_child_is_skipped_once_its_probe_turn_is_taken(clients, enrichment_on, quick_trip,
                                                                       monkeypatch):
    _fail(LEADMAGIC)
    seen = []
    monkeypatch.setattr(call_service, "relay", _relay_by_provider(
        {"leadmagic": [(503, {"message": "down"})], "tomba": [TOMBA_MISS, TOMBA_MISS]}, seen))
    # the first call after the trip is the probe: asked where it ranks
    r = await clients.post(f"/call/{ROUTED}", json={"email": "a@example.com"}, headers=HEADERS)
    assert [s[0] for s in seen] == ["leadmagic", "tomba"]
    # the next one skips it, and says why
    seen.clear()
    r = await clients.post(f"/call/{ROUTED}", json={"email": "a@example.com"}, headers=HEADERS)
    assert r.status_code == 200, r.text
    assert [s[0] for s in seen] == ["tomba"]
    doc = r.json()["_treg"]
    assert doc["outcome"] == "miss" and "incomplete" not in doc
    skipped = [d for d in doc["dropped"] if d["endpoint_id"] == LEADMAGIC]
    assert skipped and skipped[0]["health"] == "failing" and "failing right now" in skipped[0]["why"]


async def test_a_failing_child_is_still_asked_when_nothing_else_is_left(clients, enrichment_on, quick_trip,
                                                                        monkeypatch):
    for endpoint_id in (LEADMAGIC, TOMBA):
        _fail(endpoint_id)
        assert await route_health.probe(endpoint_id)   # spend the probe turn
    seen = []
    monkeypatch.setattr(call_service, "relay", _relay_by_provider({"leadmagic": [TOMBA_MISS], "tomba": [TOMBA_MISS]}, seen))
    r = await clients.post(f"/call/{ROUTED}", json={"email": "a@example.com"}, headers=HEADERS)
    assert r.status_code == 200, r.text
    assert {s[0] for s in seen} == {"leadmagic", "tomba"}


async def test_observe_mode_reports_but_never_skips(clients, enrichment_on, quick_trip, monkeypatch):
    monkeypatch.setenv("TREG_ROUTE_HEALTH", "observe")
    get_settings.cache_clear()
    _fail(LEADMAGIC)
    assert await route_health.probe(LEADMAGIC)
    seen = []
    monkeypatch.setattr(call_service, "relay", _relay_by_provider(
        {"leadmagic": [(503, {"message": "down"})], "tomba": [TOMBA_MISS]}, seen))
    r = await clients.post(f"/call/{ROUTED}", json={"email": "a@example.com"}, headers=HEADERS)
    assert r.status_code == 200, r.text
    assert [s[0] for s in seen] == ["leadmagic", "tomba"]


# ---- review fixes ----------------------------------------------------------------------------

def test_an_async_child_has_no_time_bound_once_it_may_hold_an_accepted_task():
    """A submission the provider accepted keeps its hold and answers 202 pending; cancelling the
    child after acceptance would release a hold a live task still owns. The bridge bounds the wait."""
    from treg.application.call import route as call_route
    sync, task = _cand("a"), _cand("b")
    task.endpoint["async"] = {"poll": {"endpoint": "b.poll"}}
    assert call_route._child_timeout_s(sync) is not None
    assert call_route._child_timeout_s(task) is None


def test_only_the_callers_own_prefer_outranks_health():
    """A contract default or a published rule names an order; a child judged slow or failing right
    now is still asked after the healthy ones. Only an explicit caller prefer keeps it first."""
    cands = [_cand("slow", health="slow", price=1), _cand("fine", price=2)]
    assert [c.endpoint["provider"] for c in rank(cands, prefer=["slow"])] == ["fine", "slow"]
    assert [c.endpoint["provider"] for c in rank(cands, prefer=["slow"], caller_prefer=True)] == ["slow", "fine"]
    cands[1].ignored = ("platform",)
    assert rank(cands, leading_filters={"platform"}) == [cands[1], cands[0]]


async def test_a_failing_child_is_kept_when_it_is_the_only_one_within_the_ceiling(quick_trip):
    from treg.application.call import route as call_route
    failing, dear = _cand("leadmagic", price=6_250), _cand("tomba", price=8_900)
    _fail(failing.endpoint["id"])
    assert await route_health.probe(failing.endpoint["id"])   # the probe turn is taken
    cands, dropped = [failing, dear], []
    await call_route._apply_health(cands, dropped, probe=True, max_cost_micro=7_500)
    assert failing in cands and failing.health == "failing" and dropped == []
    # with room for the other, it is dropped as before
    cands, dropped = [failing, dear], []
    failing.health = "ok"
    await call_route._apply_health(cands, dropped, probe=True, max_cost_micro=10_000)
    assert cands == [dear] and dropped[0]["health"] == "failing"


@pytest.mark.parametrize("error,counted", [
    ("PoolTimeout", 0),   # treg's own connection pool was full: the request never left
    ("ConnectError", 1),  # the provider could not be reached
])
async def test_a_local_pool_wait_is_not_the_provider_failing(clients, enrichment_on, monkeypatch,
                                                             error, counted):
    import httpx
    scripted = _relay_by_provider({"tomba": [TOMBA_MISS]}, [])

    async def relay(request, upstream_url, *args, **kwargs):
        if "leadmagic" in upstream_url:
            relay_module.ON_SEND.get()()   # relay marks the send before httpx waits for a pool slot
            raise getattr(httpx, error)("no connection")
        return await scripted(request, upstream_url, *args, **kwargs)

    monkeypatch.setattr(call_service, "relay", relay)
    r = await clients.post(f"/call/{ROUTED}", json={"email": "a@example.com"}, headers=HEADERS)
    assert r.status_code == 200, r.text
    assert r.json()["_treg"]["tried"][0]["provider"] == "leadmagic"
    await asyncio.sleep(0)   # the background store writes
    route_health.reset()
    assert (await route_health.read([LEADMAGIC]))[LEADMAGIC].failed == counted
    await _no_holds()


# ---- a provider's own failure under a 4xx ----------------------------------------------------

X_SEARCH = "treg.x.search.posts"
TIKHUB_X = "tikhub.x.twitter-web-fetch-search-timeline"
ANYAPI_X = "anyapi.x.search.posts"
# TikHub's answer for its own short failure, as relayed; `params` echoes the caller's request.
TIKHUB_RETRY = (400, {"detail": {"code": 400, "message": "Request failed. Please retry. Check the docs below "
                                 "to verify your parameters.", "router": "/api/v1/twitter/web/fetch_search_timeline",
                                 "params": {"keyword": "openai", "search_type": "Top"}}})
TIKHUB_HIT = (200, {"data": {"timeline": [{"tweet_id": "1", "text": "hello"}], "next_cursor": "c1"}})
ANYAPI_HIT = (200, {"output": {"found": True, "data": {"items": [{"id": "9", "text": "hi"}]}}, "costUsd": 0.00075})
X_HEADERS = {"X-Treg-Route-Prefer": "tikhub,anyapi", "X-Treg-Route-Exclude": "justoneapi"}


@pytest.fixture
def x_search_on(monkeypatch, platform_on):
    for p in ("TIKHUB", "ANYAPI"):
        monkeypatch.setenv(f"TREG_PLATFORM_KEY_{p}", f"PLATFORM-{p}-KEY")
    monkeypatch.setenv("TREG_PLATFORM_PROVIDERS", "tikhub,anyapi")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def test_a_declared_failure_body_is_one_providers_exact_answer():
    retry = b'{"detail":{"code":400,"message":"Request failed. Please retry. Check the docs below"}}'
    assert rules.failure_body("tikhub", 400, retry)
    assert not rules.failure_body("tikhub", 422, retry)                 # another status
    assert not rules.failure_body("scrapecreators", 400, retry)         # another provider
    assert not rules.failure_body("tikhub", 400, b'{"detail":{"code":400,"message":"Invalid keyword"}}')
    # TikHub echoes the caller's query under `params`: a caller's own `message` is not TikHub's field
    for echoed in (b'{"detail":{"message":"Invalid keyword","params":{"message":"Request failed. Please retry"}}}',
                   b'{"message":"Request failed. Please retry","detail":{"message":"Invalid keyword"}}',
                   b'{"detail":{"message":"Invalid: Request failed. Please retry"}}',
                   b'{"detail":"\\"message\\":\\"Request failed. Please retry"}', b'not json', b'[]'):
        assert not rules.failure_body("tikhub", 400, echoed), echoed
    assert not rules.failure_body(None, None, None)


def test_a_declared_failure_body_is_the_providers_error_and_any_other_400_stays_a_rejection():
    import json as _json
    from treg.application.call import route as call_route
    from treg.domain.catalog import store as catalog_store
    cat = catalog_store.load()
    ep, contract, adapter = cat.by_id[TIKHUB_X], cat.contracts["x.search.posts"], cat.adapters[TIKHUB_X]
    retry = _json.dumps(TIKHUB_RETRY[1]).encode()
    for tier in ("platform", "credential"):
        assert call_route.child_outcome(ep, contract, adapter, 400, retry, tier=tier).kind == "error"
        assert call_route.child_outcome(ep, contract, adapter, 400, b'{"detail":{"message":"bad keyword"}}',
                                        tier=tier).kind == "rejected"


async def _outcomes(endpoint_id: str) -> list[str | None]:
    from treg import audit
    from treg.models import CallRecord
    await audit.drain()
    async with session_maker() as db:
        return list((await db.execute(select(CallRecord.outcome).where(
            CallRecord.endpoint_id == endpoint_id).order_by(CallRecord.id))).scalars().all())


async def _second_team(clients):
    """A client signed in as another team, on the same app."""
    from httpx import ASGITransport, AsyncClient
    from conftest import verified_signup
    other = AsyncClient(transport=ASGITransport(app=clients._transport.app), base_url="http://registry")
    r = await verified_signup(other, json={"email": "ada@other-team.dev"})
    assert r.status_code == 200, r.text
    other.headers["X-Treg-Token"] = r.json()["token"]
    return other


async def test_one_teams_retry_400s_never_demote_the_child_and_two_teams_do_until_it_recovers(
        clients, x_search_on, quick_trip, monkeypatch):
    """TikHub sends its retry 400 for its own failures and for requests that never work, so one
    team's answers alone never move its health: the walk goes on for that team and the child stays
    in every plan. Once a second team gets one, they all count, calls skip the child without
    adding to its window, and one window after it answers again it is asked first on every call."""
    seen = []
    monkeypatch.setattr(call_service, "relay", _relay_by_provider(
        {"tikhub": [TIKHUB_RETRY] * 22, "anyapi": [ANYAPI_HIT] * 26}, seen))

    async def call(client=clients):
        seen.clear()
        r = await client.post(f"/call/{X_SEARCH}", json={"q": "openai"}, headers=X_HEADERS)
        assert r.status_code == 200, r.text
        await asyncio.sleep(0)   # the background store writes
        return r.json()["_treg"], [s[0] for s in seen]

    # one team, 20 such answers: each call is served by the next provider, the child is never dropped
    for _ in range(20):
        doc, asked = await call()
        assert asked == ["tikhub", "anyapi"] and doc["served_by"] == ANYAPI_X
        assert (doc["tried"][0]["outcome"], doc["tried"][0]["status"]) == ("error", 400)
    assert (await route_health.read([TIKHUB_X]))[TIKHUB_X] == rules.Tally(20, 0, 0)

    # a second team gets the same answer: now it is the provider's, and every one of them counts
    other = await _second_team(clients)
    try:
        doc, asked = await call(other)
        assert asked == ["tikhub", "anyapi"]
        assert (await route_health.read([TIKHUB_X]))[TIKHUB_X] == rules.Tally(21, 21, 0)
        doc, asked = await call()                   # the probe turn: asked once more, still failing
        assert asked == ["tikhub", "anyapi"]
        # degraded: traffic continues without it, and the calls that skip it do not extend its window
        for client in (clients, other, clients):
            doc, asked = await call(client)
            assert asked == ["anyapi"] and doc["served_by"] == ANYAPI_X
            assert [d["health"] for d in doc["dropped"] if d["endpoint_id"] == TIKHUB_X] == ["failing"]
        assert (await route_health.read([TIKHUB_X]))[TIKHUB_X] == rules.Tally(22, 22, 0)
        assert await _outcomes(TIKHUB_X) == ["failed"] * 22

        # recovered: one window later its failures are gone and it is asked first on every call
        window_s, width = route_health._window()
        later = time.time() + window_s + width
        monkeypatch.setattr(route_health.time, "time", lambda: later)
        route_health.reset()
        monkeypatch.setattr(call_service, "relay", _relay_by_provider({"tikhub": [TIKHUB_HIT] * 2}, seen))
        for client in (clients, other):
            doc, asked = await call(client)
            assert asked == ["tikhub"] and doc["served_by"] == TIKHUB_X
            assert TIKHUB_X not in [d["endpoint_id"] for d in doc.get("dropped", [])]
        assert (await route_health.read([TIKHUB_X]))[TIKHUB_X] == rules.Tally(2, 0, 0)
    finally:
        await other.aclose()


async def test_a_direct_calls_retry_400_is_stored_as_on_any_4xx(clients, x_search_on, monkeypatch):
    """A direct caller's own request can draw the retry 400, so its row carries no `failed`, it is
    no health strike and it does not move the endpoint's published rate; the answer is relayed as sent."""
    from treg.domain.catalog import stats as endpoint_stats
    monkeypatch.setattr(call_service, "relay", _relay_by_provider({"tikhub": [TIKHUB_RETRY] * 6}, []))
    for _ in range(6):
        r = await clients.get(f"/call/{TIKHUB_X}", params={"keyword": "openai"})
        assert r.status_code == 400 and r.json() == TIKHUB_RETRY[1]
    await asyncio.sleep(0)
    assert await _outcomes(TIKHUB_X) == [None] * 6
    assert (await route_health.read([TIKHUB_X])).get(TIKHUB_X, rules.Tally()) == rules.Tally()
    async with session_maker() as db:
        seen = (await endpoint_stats.observed(db, [TIKHUB_X]))[TIKHUB_X]
    assert seen["samples"] == 6 and seen["ok_rate"] is None and seen.get("decided", 0) == 0


async def test_failures_kept_under_a_team_count_only_when_two_teams_share_them():
    store = kv.LocalStore()
    for _ in range(20):
        await store.note_route_health("e", 10, failed=True, slow=False, ttl_s=60, team=7)
    await store.note_route_health("e", 10, failed=True, slow=False, ttl_s=60)        # a 5xx: counts alone
    assert (await store.read_route_health(["e"], [10, 11])) == {"e": (21, 1, 0)}
    await store.note_route_health("e", 11, failed=True, slow=False, ttl_s=60, team=8)  # another bucket of the window
    assert (await store.read_route_health(["e"], [10, 11])) == {"e": (22, 22, 0)}
    assert (await store.read_route_health(["e"], [11])) == {"e": (1, 0, 0)}           # the first team aged out


async def test_a_call_only_tikhubs_retry_400_answered_is_a_route_failure_not_the_callers_fault(
        clients, x_search_on, monkeypatch):
    monkeypatch.setattr(call_service, "relay", _relay_by_provider({"tikhub": [TIKHUB_RETRY]}, []))
    before = await _balance(clients)
    r = await clients.post(f"/call/{X_SEARCH}", json={"q": "openai"},
                           headers={"X-Treg-Route-Exclude": "justoneapi,anyapi"})
    assert r.status_code == 502 and r.json()["detail"]["error"] == "route_failed", r.text
    assert await _balance(clients) == before
    await _no_holds()


async def test_a_callers_echoed_message_parameter_stays_the_callers_rejection(clients, x_search_on, monkeypatch):
    """A direct caller can send any undeclared query parameter and TikHub echoes it back: a bad
    request carrying `message=Request failed. Please retry` is still the caller's, in the walk, in
    the stored outcome and in the statistics."""
    import json as _json
    from treg.application.call import route as call_route
    from treg.domain.catalog import store as catalog_store
    echoed = {"detail": {"code": 400, "message": "Invalid search_type", "params": {
        "keyword": "openai", "message": "Request failed. Please retry"}}}
    cat = catalog_store.load()
    assert call_route.child_outcome(cat.by_id[TIKHUB_X], cat.contracts["x.search.posts"], cat.adapters[TIKHUB_X],
                                    400, _json.dumps(echoed).encode(), tier="platform").kind == "rejected"
    monkeypatch.setattr(call_service, "relay", _relay_by_provider({"tikhub": [(400, echoed)]}, []))
    r = await clients.get(f"/call/{TIKHUB_X}", params={"keyword": "openai", "message": "Request failed. Please retry"})
    assert r.status_code == 400 and r.json() == echoed
    assert await _outcomes(TIKHUB_X) == [None]


def test_a_key_refusal_is_a_401_or_a_403_the_providers_rule_names():
    invalid = b'{"detail":{"code":403,"message":"API token is invalid, see the docs"}}'
    assert rules.key_refused("tikhub", 403, invalid)
    assert rules.key_refused("anyprovider", 401, b"")
    assert not rules.key_refused("tikhub", 403, b'{"detail":{"message":"This account is private"}}')
    assert not rules.key_refused("tikhub", 403, b'{"detail":{"message":"x","params":{"message":"API token is invalid"}}}')
    assert not rules.key_refused("anyprovider", 403, invalid)
    assert not any(rules.key_refused("tikhub", s, invalid) for s in (400, 404, 200))


async def test_a_403_about_the_request_is_neutral_and_a_401_counts_until_the_provider_recovers(
        clients, x_search_on, quick_trip, monkeypatch):
    """A 403 no rule names may be about the target: no strike, no statistic. A 401 on treg's key
    is the account's: strikes, then the child leaves the plan, and one window after it answers
    again it is asked first on every call."""
    seen = []
    private = (403, {"detail": {"code": 403, "message": "This account is private"}})
    monkeypatch.setattr(call_service, "relay", _relay_by_provider(
        {"tikhub": [private] * 3, "anyapi": [ANYAPI_HIT] * 3}, seen))

    async def call():
        seen.clear()
        r = await clients.post(f"/call/{X_SEARCH}", json={"q": "openai"}, headers=X_HEADERS)
        assert r.status_code == 200, r.text
        await asyncio.sleep(0)
        return [s[0] for s in seen]

    for _ in range(3):
        assert await call() == ["tikhub", "anyapi"]      # never dropped: three neutral answers
    assert (await route_health.read([TIKHUB_X]))[TIKHUB_X] == rules.Tally(3, 0, 0)
    assert await _outcomes(TIKHUB_X) == [None] * 3

    route_health.reset()
    later = time.time() + sum(route_health._window())
    monkeypatch.setattr(route_health.time, "time", lambda: later)
    unauthorized = (401, {"detail": {"code": 401, "message": "Unauthorized"}})
    monkeypatch.setattr(call_service, "relay", _relay_by_provider(
        {"tikhub": [unauthorized] * 3, "anyapi": [ANYAPI_HIT] * 5}, seen))
    for _ in range(3):                                   # two strikes, then the probe turn
        assert await call() == ["tikhub", "anyapi"]
    assert (await route_health.read([TIKHUB_X]))[TIKHUB_X] == rules.Tally(3, 3, 0)
    for _ in range(2):
        assert await call() == ["anyapi"]                # degraded: skipped, its window not extended
    assert (await route_health.read([TIKHUB_X]))[TIKHUB_X] == rules.Tally(3, 3, 0)
    assert (await _outcomes(TIKHUB_X))[3:] == ["failed"] * 3

    later2 = later + sum(route_health._window())
    monkeypatch.setattr(route_health.time, "time", lambda: later2)
    route_health.reset()
    monkeypatch.setattr(call_service, "relay", _relay_by_provider({"tikhub": [TIKHUB_HIT] * 2}, seen))
    for _ in range(2):
        assert await call() == ["tikhub"]
    assert (await route_health.read([TIKHUB_X]))[TIKHUB_X] == rules.Tally(2, 0, 0)


# TikHub's answer to a key it does not accept.
TIKHUB_KEY_REFUSED = (403, {"detail": {"code": 403, "message": "API token is invalid, see the docs for more "
                                       "information"}})


async def test_a_refused_treg_key_counts_against_the_provider(clients, x_search_on, quick_trip, monkeypatch):
    seen = []
    monkeypatch.setattr(call_service, "relay", _relay_by_provider(
        {"tikhub": [TIKHUB_KEY_REFUSED] * 2, "anyapi": [ANYAPI_HIT] * 2}, seen))
    for _ in range(2):
        r = await clients.post(f"/call/{X_SEARCH}", json={"q": "openai"}, headers=X_HEADERS)
        assert r.status_code == 200 and r.json()["_treg"]["served_by"] == ANYAPI_X, r.text
        await asyncio.sleep(0)
    assert (await route_health.read([TIKHUB_X]))[TIKHUB_X] == rules.Tally(2, 2, 0)
    assert await _outcomes(TIKHUB_X) == ["failed", "failed"]


async def test_a_teams_own_refused_key_is_never_counted(clients, x_search_on, quick_trip, monkeypatch):
    """The same 403 on a team's own key is the team's: no health strike, no statistic, and the
    answer reaches a direct caller as the provider sent it."""
    await clients.post("/secrets", json={"name": "tikhub", "value": "MY-TIKHUB-KEY"})
    seen = []
    monkeypatch.setattr(call_service, "relay", _relay_by_provider(
        {"tikhub": [TIKHUB_KEY_REFUSED] * 2, "anyapi": [ANYAPI_HIT]}, seen))
    r = await clients.post(f"/call/{X_SEARCH}", json={"q": "openai"}, headers=X_HEADERS)
    assert r.json()["_treg"]["tried"][0]["provider"] == "tikhub", r.text
    r = await clients.get(f"/call/{TIKHUB_X}", params={"keyword": "openai"})
    assert r.status_code == 403 and r.json() == TIKHUB_KEY_REFUSED[1]
    await asyncio.sleep(0)
    assert (await route_health.read([TIKHUB_X])).get(TIKHUB_X, rules.Tally()) == rules.Tally()
    assert await _outcomes(TIKHUB_X) == [None, None]
    async with session_maker() as db:
        from treg.models import CallRecord
        tiers = (await db.execute(select(CallRecord.credential_tier).where(
            CallRecord.endpoint_id == TIKHUB_X))).scalars().all()
    assert tiers == ["credential", "credential"]


async def test_a_key_refusal_the_capacity_system_reads_is_not_a_health_strike(clients, enrichment_on, quick_trip,
                                                                               monkeypatch):
    """Hunter's per-minute limit is a 403 the signature table reads as a burst: capacity's, never health's."""
    seen = []
    monkeypatch.setattr(call_service, "relay", _relay_by_provider(
        {"hunter": [(403, {"errors": [{"id": "too_many_requests"}]})], "tomba": [TOMBA_MISS]}, seen))
    r = await clients.post(f"/call/{ROUTED}", json={"email": "a@example.com"},
                           headers={"X-Treg-Route-Prefer": "hunter,tomba", "X-Treg-Route-Exclude": "leadmagic"})
    assert r.status_code == 200 and [s[0] for s in seen] == ["hunter", "tomba"], r.text
    await asyncio.sleep(0)
    assert (await route_health.read(["hunter.people.email.verify"])).get(
        "hunter.people.email.verify", rules.Tally()).failed == 0
    assert await _outcomes("hunter.people.email.verify") == [None]
