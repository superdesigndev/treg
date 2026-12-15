"""What a routed endpoint's logical calls are charged per hit (`stats.routed_costs`).

The router marks its root row (`CallRecord.route_cost_hit`) only when the row's charge is evidence of
what the job costs; the catalog stats fold sums those rows per team and day; the reader publishes a
value only above the sample and team floors, from the recent window first.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import httpx
import pytest
from httpx import AsyncClient
from sqlmodel import select

from treg import audit
from treg.application import catalog_stats
from treg.application.call import service as call_service
from treg.config import get_settings
from treg.domain.catalog import stats
from treg.infra.catalog_observations import CachedEndpointObservationReader, PostgresEndpointObservationReader
from treg.infra.db import session_maker
from treg.infra.upstream import relay as relay_module
from treg.models import CallRecord, EndpointStatCursor, Org, RoutedCostDay

from conftest import seed_teams
from test_bounceban_async import EMAIL, VERIFYING, Upstream, _finished, bounceban_on, fast_polls  # noqa: F401
from test_marketplace_call import platform_on  # noqa: F401
from test_route_quality_upgrade import EMAIL as ENRICH_EMAIL, HARVEST_FIRST, _named, _Reader, enrich_on  # noqa: F401
from test_routing import ROUTED, _relay_by_provider, enrichment_on  # noqa: F401

HIT = (200, {"data": {"email": "p@stripe.com", "score": 90, "verification": {"status": "valid"}}})
MISS = (200, {"data": {"email": None, "score": None}})
PERSON = {"full_name": "Patrick Collison", "domain": "stripe.com"}
VERIFY_JOB = "treg.people.email.verify"


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


async def _rows(call_ref: str) -> dict[str, CallRecord]:
    await audit.drain()
    async with session_maker() as db:
        rows = (await db.execute(select(CallRecord).where(CallRecord.call_ref.startswith(call_ref)))).scalars()
        return {row.call_ref: row for row in rows}


async def _fold() -> None:
    result = await catalog_stats.refresh(session_maker, now=_now() + catalog_stats.LAG + timedelta(seconds=1))
    assert result["caught_up"]


async def _cost_days() -> list[tuple]:
    async with session_maker() as db:
        rows = (await db.execute(select(RoutedCostDay))).scalars().all()
    return sorted((r.endpoint_id, r.org_id, r.calls, r.hits, r.charged_micro) for r in rows)


SEARCH = "treg.web.search"
EMPTY = (200, {"results": [], "usage": {"credits": 1}})
FOUND = (200, {"results": [{"title": "Example", "url": "https://example.com"}], "costDollars": {"total": 0.007}})


@pytest.fixture
def search_on(monkeypatch, platform_on):
    monkeypatch.setenv("TREG_PLATFORM_KEY_TAVILY", "PLATFORM-TAVILY")
    monkeypatch.setenv("TREG_PLATFORM_KEY_EXA", "PLATFORM-EXA")
    monkeypatch.setenv("TREG_PLATFORM_PROVIDERS", "tavily,exa")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


async def _search(clients: AsyncClient, monkeypatch, answers: dict, **headers):
    monkeypatch.setattr(call_service, "relay", _relay_by_provider(answers, []))
    r = await clients.post(f"/call/{SEARCH}", json={"q": "example query", "limit": 3},
                           headers={"X-Treg-Route-Prefer": "tavily,exa", **headers})
    assert r.status_code == 200, r.text
    return r


async def test_a_multi_attempt_call_counts_once_with_everything_it_was_charged(
        clients: AsyncClient, search_on, monkeypatch):
    r = await _search(clients, monkeypatch, {"tavily": [EMPTY], "exa": [FOUND]})
    tried = r.json()["_treg"]["tried"]
    assert [t["outcome"] for t in tried] == ["miss", "hit"] and all(t["charged_micro"] > 0 for t in tried)
    total = int(r.headers["X-Treg-Cost-Micro"])
    assert total == sum(t["charged_micro"] for t in tried)

    rows = await _rows(r.headers["X-Treg-Call-Id"])
    parent = rows[r.headers["X-Treg-Call-Id"]]
    assert parent.route_cost_hit is True and parent.cost_charged_micro == total
    assert parent.hit is None, "reliability keeps the status rule for routed rows"
    assert [row.route_cost_hit for ref, row in rows.items() if ref != parent.call_ref] == [None, None]

    await _fold()
    assert await _cost_days() == [(SEARCH, parent.org_id, 1, 1, total)]


async def test_a_charge_the_ledger_did_not_take_is_no_evidence(clients: AsyncClient, search_on, monkeypatch):
    from treg.application.call import settle as call_settle

    async def ledger_down(*args, **kwargs):
        raise RuntimeError("ledger unavailable")

    monkeypatch.setattr(call_settle.ledger, "close_holds_in_transaction", ledger_down)
    r = await _search(clients, monkeypatch, {"tavily": [EMPTY], "exa": [FOUND]})
    assert r.json()["_treg"]["outcome"] == "hit" and int(r.headers["X-Treg-Cost-Micro"]) > 0
    parent = (await _rows(r.headers["X-Treg-Call-Id"]))[r.headers["X-Treg-Call-Id"]]
    assert parent.route_cost_hit is None, "the holds are left to the reaper: the caller pays nothing"


async def test_a_reported_charge_past_the_teams_credit_is_no_evidence(clients: AsyncClient, search_on, monkeypatch):
    dear = (200, {"results": [{"title": "Example", "url": "https://example.com"}], "costDollars": {"total": 900.0}})
    r = await _search(clients, monkeypatch, {"tavily": [EMPTY], "exa": [dear]})
    assert r.json()["_treg"]["outcome"] == "hit"
    parent = (await _rows(r.headers["X-Treg-Call-Id"]))[r.headers["X-Treg-Call-Id"]]
    assert parent.route_cost_hit is None, "the ledger took less than the call reported"


@pytest.mark.parametrize(("upgrade_close_fails", "evidence"), [(False, True), (True, None)])
async def test_an_upgrade_the_ledger_did_not_take_leaves_its_root_without_evidence(
        clients: AsyncClient, enrich_on, monkeypatch, upgrade_close_fails, evidence):
    from treg.application.call import route as call_route
    from treg.application.call import settle as call_settle
    real = call_settle.ledger.close_holds_in_transaction

    async def upgrade_close_down(db, closings, *args, **kwargs):
        if upgrade_close_fails and any(":u:" in closing.call_id for closing in closings):
            raise RuntimeError("ledger unavailable")
        return await real(db, closings, *args, **kwargs)

    monkeypatch.setattr(call_settle.ledger, "close_holds_in_transaction", upgrade_close_down)
    monkeypatch.setattr(call_route, "_route_quality_reader", _Reader(HARVEST_FIRST))
    monkeypatch.setattr(call_service, "relay", _relay_by_provider({
        "blitz": [(200, _named("blitzapi.people.email.reverse", "Alex", "Example"))],
        "harvest": [(200, _named("harvestapi.linkedin.user.profile", "alex", "EXAMPLE"))]}, []))
    r = await clients.post("/call/treg.people.enrich", json=ENRICH_EMAIL, headers={"X-Treg-Route-Upgrade": "linkedin_url"})
    assert r.status_code == 200 and r.json()["_treg"]["upgrade"]["upgraded"] is True, r.text
    parent = (await _rows(r.headers["X-Treg-Call-Id"]))[r.headers["X-Treg-Call-Id"]]
    assert parent.route_cost_hit is evidence


async def test_a_charged_miss_is_a_call_without_a_hit(clients: AsyncClient, search_on, monkeypatch):
    r = await _search(clients, monkeypatch, {"tavily": [EMPTY]}, **{"X-Treg-Route-Waterfall": "0"})
    assert r.json()["_treg"]["outcome"] == "miss"
    charged = int(r.headers["X-Treg-Cost-Micro"])
    assert charged > 0
    parent = (await _rows(r.headers["X-Treg-Call-Id"]))[r.headers["X-Treg-Call-Id"]]
    assert parent.route_cost_hit is False and parent.cost_charged_micro == charged

    await _fold()
    assert await _cost_days() == [(SEARCH, parent.org_id, 1, 0, charged)]


async def test_a_call_on_the_teams_own_key_is_no_cost_evidence(clients: AsyncClient, enrichment_on, monkeypatch):
    monkeypatch.setattr(call_service, "relay", _relay_by_provider({"tomba": [MISS], "hunter": [HIT]}, []))
    await clients.post("/secrets", json={"name": "hunter", "value": "MY-HUNTER-KEY"})
    r = await clients.post(f"/call/{ROUTED}", json=PERSON)
    assert r.status_code == 200 and r.json()["_treg"]["tier"] == "credential", r.text
    parent = (await _rows(r.headers["X-Treg-Call-Id"]))[r.headers["X-Treg-Call-Id"]]
    assert parent.route_cost_hit is None

    await _fold()
    assert await _cost_days() == []


async def test_an_own_key_attempt_that_failed_on_the_wire_still_excludes_the_call(
        clients: AsyncClient, enrichment_on, monkeypatch):
    relay = _relay_by_provider({"tomba": [HIT]}, [])

    async def own_key_times_out(request, upstream_url, *args, **kwargs):
        if "hunter" in upstream_url:
            if (on_send := relay_module.ON_SEND.get()) is not None:
                on_send()
            raise httpx.ConnectTimeout("own key timed out")
        return await relay(request, upstream_url, *args, **kwargs)

    monkeypatch.setattr(call_service, "relay", own_key_times_out)
    await clients.post("/secrets", json={"name": "hunter", "value": "MY-HUNTER-KEY"})
    r = await clients.post(f"/call/{ROUTED}", json=PERSON)
    assert r.status_code == 200, r.text
    tried = r.json()["_treg"]["tried"]
    assert tried[0]["provider"] == "hunter" and tried[0]["outcome"] == "error"
    assert r.json()["_treg"]["served_by"] == "tomba.people.email.find"
    parent = (await _rows(r.headers["X-Treg-Call-Id"]))[r.headers["X-Treg-Call-Id"]]
    assert parent.route_cost_hit is None


@pytest.mark.parametrize(("repeat_percent", "evidence"), [(0, None), (10, True)])
async def test_a_free_archive_answer_is_no_cost_evidence_and_a_charged_one_is(
        clients: AsyncClient, enrichment_on, monkeypatch, repeat_percent, evidence):
    tomba = "tomba.people.email.find"
    monkeypatch.setattr(get_settings(), "archive_mode", "serve")
    monkeypatch.setattr(get_settings(), "archive_serve_endpoints", tomba)
    monkeypatch.setattr(get_settings(), "archive_serve_percent", 100)
    monkeypatch.setattr(get_settings(), "archive_hit_repeat_price_percent", repeat_percent)
    from treg import archive
    from treg.domain.catalog import store as catalog_store
    monkeypatch.setitem(catalog_store.load().by_id[tomba], "cache", "transient")
    monkeypatch.setattr(call_service, "relay", _relay_by_provider({"tomba": [HIT]}, []))
    headers = {"X-Treg-Route-Prefer": "tomba"}
    first = await clients.post(f"/call/{ROUTED}", json=PERSON, headers=headers)
    assert first.status_code == 200, first.text
    await archive.drain()
    again = await clients.post(f"/call/{ROUTED}", json=PERSON, headers=headers)
    assert again.status_code == 200 and again.json()["_treg"]["outcome"] == "hit", again.text
    assert (int(again.headers["X-Treg-Cost-Micro"]) > 0) is (repeat_percent > 0)

    rows = await _rows(again.headers["X-Treg-Call-Id"])
    assert rows[again.headers["X-Treg-Call-Id"] + ":r0"].cached, "the archive answered the second call"
    assert rows[again.headers["X-Treg-Call-Id"]].route_cost_hit is evidence


async def _parent_row(org_id: int, *, ago: timedelta, hit: bool | None, charged: int,
                      endpoint_id: str = ROUTED, status: int = 200, n: int = 1) -> None:
    await seed_teams(org_id)
    async with session_maker() as db:
        db.add_all(CallRecord(org_id=org_id, user_email="a@b.c", tool_name=endpoint_id, method="POST", path="/x",
                              status_code=status, endpoint_id=endpoint_id, provider="treg",
                              credential_tier="routed", cost_charged_micro=charged, route_cost_hit=hit,
                              created_at=_now() - ago) for _ in range(n))
        await db.commit()


async def test_the_fold_skips_eval_teams_and_rows_that_are_not_evidence(clients, monkeypatch):
    monkeypatch.setattr(get_settings(), "call_events_eval_orgs", "7")
    await _parent_row(5, ago=timedelta(days=1), hit=True, charged=10_000)
    await _parent_row(5, ago=timedelta(days=1), hit=False, charged=4_000)
    await _parent_row(5, ago=timedelta(days=1), hit=None, charged=99_000)   # own key, free answer, unsettled
    await _parent_row(7, ago=timedelta(days=1), hit=True, charged=99_000)   # an eval team
    await _parent_row(6, ago=timedelta(days=31), hit=True, charged=99_000)  # outside the window
    await _fold()
    assert await _cost_days() == [(ROUTED, 5, 2, 1, 14_000)]


async def test_the_fold_writes_nothing_for_a_team_deleted_before_it(clients):
    await _parent_row(5, ago=timedelta(days=1), hit=True, charged=10_000)
    await _parent_row(6, ago=timedelta(days=1), hit=True, charged=20_000)
    async with session_maker() as db:
        await db.delete(await db.get(Org, 6))
        await db.commit()
    await _fold()
    assert await _cost_days() == [(ROUTED, 5, 1, 1, 10_000)]


async def _reader_costs() -> stats.RoutedCostSnapshot:
    return await PostgresEndpointObservationReader(session_maker).routed_costs([ROUTED])


HITS, TEAMS = stats.MIN_HIT_SAMPLES, stats.MIN_COST_TEAMS


async def test_the_reader_publishes_the_recent_window_then_the_longer_one_then_nothing(clients):
    assert (HITS, TEAMS) == (20, 5)
    for org in range(1, TEAMS):
        await _parent_row(org, ago=timedelta(days=20), hit=True, charged=30_000, n=5)
    await _fold()
    assert await _reader_costs() == {}, "twenty hits from four teams: below the team floor in every window"

    await _parent_row(TEAMS, ago=timedelta(days=20), hit=True, charged=30_000)
    await _parent_row(TEAMS, ago=timedelta(days=20), hit=False, charged=6_000)
    await _fold()
    cost = (await _reader_costs())[ROUTED]
    assert {k: cost[k] for k in ("cost_per_hit_micro", "hits", "calls", "window_days")} == {
        "cost_per_hit_micro": 30_286, "hits": 21, "calls": 22, "window_days": 30}  # 636_000 / 21
    assert datetime.fromisoformat(cost["computed_at"].removesuffix("Z")) <= _now()

    for org in range(10, 10 + TEAMS):
        await _parent_row(org, ago=timedelta(days=1), hit=True, charged=10_000, n=4)
    await _fold()
    cost = (await _reader_costs())[ROUTED]
    assert (cost["cost_per_hit_micro"], cost["hits"], cost["window_days"]) == (10_000, 20, 7)
    assert _spread(cost) == (30_000, 30_000, 30, 41), "ten teams with a successful call: the 30-day window"


async def test_the_cached_reader_serves_routed_costs_without_waiting_on_the_database(clients):
    for org in range(1, TEAMS + 1):
        await _parent_row(org, ago=timedelta(days=1), hit=True, charged=8_000, n=4)
    await _fold()
    reader = CachedEndpointObservationReader(PostgresEndpointObservationReader(session_maker))
    try:
        assert await reader.routed_costs([ROUTED]) == {}, "a cold cache answers at once, empty"
        await reader.wait_for_idle()
        assert (await reader.routed_costs([ROUTED]))[ROUTED]["cost_per_hit_micro"] == 8_000
        assert await reader.get_many([ROUTED]) == {}, "observations keep their own entries"
    finally:
        await reader.aclose()


def _day(days_ago: int, at: datetime) -> str:
    return (at - timedelta(days=days_ago)).strftime("%Y-%m-%d")


def _teams(n: int, hits: list[int], at: datetime, charged: int = 9_000) -> list[stats.CostDay]:
    return [stats.CostDay(ROUTED, _day(1, at), org, h, h, charged * h) for org, h in zip(range(1, n + 1), hits)]


def test_a_cost_needs_the_hit_floor_from_the_team_floor():
    at = _now()
    assert stats.routed_costs([stats.CostDay(ROUTED, _day(1, at), 1, 500, 400, 4_000_000)], now=at) == {}
    assert stats.routed_costs(_teams(4, [5, 5, 5, 5], at), now=at) == {}, "twenty hits, four teams"
    assert stats.routed_costs(_teams(5, [4, 4, 4, 4, 3], at), now=at) == {}, "five teams, nineteen hits"
    cost = stats.routed_costs(_teams(5, [4, 4, 4, 4, 4], at), now=at)[ROUTED]
    assert (cost["cost_per_hit_micro"], cost["hits"], cost["window_days"]) == (9_000, 20, 7)


def test_the_cost_per_hit_rounds_to_the_nearest_micro_dollar():
    at = _now()
    days = [stats.CostDay(ROUTED, _day(2, at), org, 4, 4, 20_002) for org in range(1, 6)]
    assert stats.routed_costs(days, now=at)[ROUTED]["cost_per_hit_micro"] == 5_001  # 100_010 / 20 = 5_000.5


def _spread_teams(costs_and_successes: list[tuple[int, int]], at: datetime, days_ago: int = 1,
                  first_org: int = 1) -> list[stats.CostDay]:
    return [stats.CostDay(ROUTED, _day(days_ago, at), org, n, n, cost * n)
            for org, (cost, n) in enumerate(costs_and_successes, start=first_org)]


def _spread(cost: dict) -> tuple:
    return (cost["cost_per_success_median_micro"], cost["cost_per_success_p90_micro"],
            cost["distribution_window_days"], cost["distribution_successes"])


def test_the_spread_across_teams_weights_each_team_by_its_successful_calls():
    at = _now()
    assert stats.MIN_SPREAD_TEAMS == 10
    even = _spread_teams([(1_000 * i, 2) for i in range(1, 11)], at)
    assert _spread(stats.routed_costs(even, now=at)[ROUTED]) == (5_000, 9_000, 7, 20)
    one_busy = _spread_teams([(1_000 * i, 1) for i in range(1, 10)] + [(10_000, 11)], at)
    assert _spread(stats.routed_costs(one_busy, now=at)[ROUTED])[:2] == (10_000, 10_000), \
        "unweighted, the median would be 5_000: the busy team's eleven successful calls outweigh the rest"


def test_a_teams_cost_per_success_carries_its_charged_misses_and_rounds_once():
    at = _now()
    days = _spread_teams([(1_000, 1)] * 9, at) + [stats.CostDay(ROUTED, _day(1, at), 10, 14, 11, 49_517)]
    cost = stats.routed_costs(days, now=at)[ROUTED]
    assert _spread(cost)[:2] == (4_502, 4_502), \
        "49_517 over eleven successful calls (4_501.5), its three charged misses included, rounded once"


def test_the_spread_needs_ten_teams_with_a_successful_call():
    at = _now()
    nine = _spread_teams([(1_000, 3)] * 9, at)
    misses_only = [stats.CostDay(ROUTED, _day(1, at), 10, 4, 0, 6_000)]
    cost = stats.routed_costs(nine + misses_only, now=at)[ROUTED]
    assert cost["cost_per_hit_micro"] == 1_222 and _spread(cost) == (None, None, None, None), \
        "the average stands on ten teams; the spread counts only the nine with a successful call"
    assert _spread(stats.routed_costs(_spread_teams([(1_000, 2)] * 10, at), now=at)[ROUTED])[0] == 1_000


def test_the_spread_needs_twenty_successful_calls():
    at = _now()
    nineteen = _spread_teams([(1_000, 2)] * 9 + [(1_000, 1)], at)
    assert stats.routed_costs(nineteen, now=at) == {}, "below the sample floor nothing is published"


def test_the_spread_takes_the_longer_window_when_the_recent_one_is_thin():
    at = _now()
    recent = _spread_teams([(2_000, 4)] * 5, at, days_ago=1)
    older = _spread_teams([(1_000, 2)] * 5, at, days_ago=20, first_org=6)
    cost = stats.routed_costs(recent + older, now=at)[ROUTED]
    assert (cost["cost_per_hit_micro"], cost["window_days"]) == (2_000, 7)
    assert _spread(cost) == (2_000, 2_000, 30, 30), "the spread needed ten teams: the 30-day window"


@pytest.mark.parametrize(("wait_s", "settlement_on_file", "status", "evidence"), [
    (5, True, 200, True),       # waited for and settled: evidence
    (5, False, 200, None),      # answered, but the task has not settled: its hold is no charge yet
    (0.05, True, 202, None),    # still running past the wait: no verdict, nothing settled
])
async def test_an_async_child_counts_only_once_it_has_settled(
        clients: AsyncClient, monkeypatch, bounceban_on, fast_polls, wait_s, settlement_on_file, status, evidence):
    from treg.application.call import route as call_route
    monkeypatch.setattr(call_service, "relay", Upstream(VERIFYING, [VERIFYING, _finished("deliverable")]))
    monkeypatch.setattr(call_route, "ROUTED_ASYNC_WAIT_SECONDS", wait_s)
    if not settlement_on_file:
        async def unsettled(*args, **kwargs):
            return {}
        monkeypatch.setattr(call_route.async_task_app, "views_for", unsettled)
    r = await clients.post(f"/call/{VERIFY_JOB}", json={"email": EMAIL}, headers={"X-Treg-Route-Prefer": "bounceban"})
    assert r.status_code == status, r.text
    parent = (await _rows(r.headers["X-Treg-Call-Id"]))[r.headers["X-Treg-Call-Id"]]
    assert parent.route_cost_hit is evidence


async def test_a_new_cursor_starts_the_cost_history_over(clients):
    for org in (1, 2, 3, 1, 2):
        await _parent_row(org, ago=timedelta(days=1), hit=True, charged=8_000)
    await _fold()
    async with session_maker() as db:
        await db.delete(await db.get(EndpointStatCursor, catalog_stats.CURSOR_ID))
        await db.commit()
    await _fold()
    assert sum(calls for *_, calls, _, _ in await _cost_days()) == 5, "a rebuild never adds to the old rows"
