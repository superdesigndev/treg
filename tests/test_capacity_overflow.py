"""Provider capacity: the overflow child cycle: the same vendor endpoint
served through a treg-owned aggregator account when treg's own account fails a tier-4 call.
Off by default; shadow mode never changes the caller's answer."""

from __future__ import annotations

import asyncio
import json
import logging
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
import pytest
from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.exc import TimeoutError as PoolTimeoutError
from sqlmodel import select

from datetime import timedelta
from treg.domain.capacity import marks as capacity_marks
from treg.domain.capacity import routes as R
from treg import audit, ratestore
from treg.application.call import overflow as O
from treg.application.call import overflow_budget
from treg.application.call import service as call_service
from treg.config import get_settings
from treg.infra import org_traffic
from treg.infra import db as infra_db
from treg.infra.db import session_maker
from treg.domain.capacity.overflow_spend import add_in_transaction
from treg.domain.capacity.policy import LatestState
from treg.domain.capacity.routes_view import view as routes_view
from treg.domain.capacity.marks import LOCK_NS, Lock
from treg.domain.capacity.sweep import STATE_NS
from treg.domain.capacity.view import view as capacity_view
from treg.models import Hold, LedgerEntry, OverflowRoute, OverflowSpend
from treg.timeutil import utcnow_naive

from test_capacity_overflow_routes import APOLLO_OUT_OF_CREDITS, APOLLO_VALIDATION, ICYPEAS_OUT_OF_CREDITS
from test_marketplace_call import EP, EP_MICRO, EP_PATH, _balance, _fake_relay, platform_on  # noqa: F401

VENDOR_BODY = {"data": {"comments": [{"id": "1", "text": "hashed"}], "cursor": 20}}


@pytest.fixture
def overflow_on(monkeypatch, platform_on):
    monkeypatch.setenv("TREG_OVERFLOW_MODE", "on")
    monkeypatch.setenv("TREG_OVERFLOW_KEY_ORTHOGONAL", "ORTH-KEY")
    monkeypatch.setenv("TREG_OVERFLOW_KEY_MONID", "MONID-KEY")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


async def _route(aggregator="orthogonal", price_micro=3_000, enabled=True, *, endpoint_id=EP, provider="tikhub",
                 method="GET", path=EP_PATH, ratio=3.0):
    async with session_maker() as db:
        db.add(OverflowRoute(endpoint_id=endpoint_id, aggregator=aggregator, provider=provider, method=method, path=path,
                             agg_slug=provider, agg_path=path, agg_price_micro=price_micro, agg_unit="call",
                             ratio=ratio, enabled=enabled, last_verified_at=utcnow_naive()))
        await db.commit()
    routes_view.invalidate()
    capacity_view.invalidate()


def _orthogonal(answers: list[tuple[int, dict]], seen: list):
    async def _send(client, req):
        seen.append(req)
        status, body = answers.pop(0)
        return httpx.Response(status, json=body, request=httpx.Request(req.method, req.url))
    return _send


async def _holds():
    async with session_maker() as db:
        return (await db.execute(select(Hold))).scalars().all()


async def _rows(model):
    if model is OverflowSpend:
        await overflow_budget.drain()
    async with session_maker() as db:
        return (await db.execute(select(model))).scalars().all()


async def test_off_by_default_the_vendor_402_is_treg_capacity_refusal(clients: AsyncClient, platform_on, monkeypatch):
    await _route()
    monkeypatch.setattr(call_service, "relay", _fake_relay(402, b'{"detail":"Insufficient balance"}'))
    seen = []
    monkeypatch.setattr(O, "_send", _orthogonal([(200, {})], seen))
    r = await clients.get(f"/call/{EP}?aweme_id=7")
    assert r.status_code == 503 and r.json()["detail"]["error"] == "provider_capacity_unavailable" and seen == [] and "X-Treg-Served-Via" not in r.headers


@pytest.fixture
def request_log(caplog):
    caplog.set_level(logging.INFO, logger=org_traffic.log.name)
    org_traffic.log.addHandler(caplog.handler)
    try:
        yield lambda: [json.loads(r.getMessage().split(" ", 1)[1]) for r in caplog.records
                       if r.name == org_traffic.log.name and r.getMessage().startswith("request ")]
    finally:
        org_traffic.log.removeHandler(caplog.handler)


async def test_findymail_shaped_402_on_tier4_runs_one_child_cycle(clients: AsyncClient, overflow_on, monkeypatch,
                                                                  request_log):
    from treg.domain.catalog import results

    monkeypatch.setattr(results, "classify", lambda *_: results.Result("empty", "test_miss"))
    await _route(price_micro=3_000)
    monkeypatch.setattr(call_service, "relay", _fake_relay(402, b'{"detail":"Insufficient balance"}'))
    seen = []
    envelope = {"success": True, "data": VENDOR_BODY, "priceCents": 0.3, "requestId": "run_1",
                "billing": {"chargedPriceCents": 0.3}}
    monkeypatch.setattr(O, "_send", _orthogonal([(200, envelope)], seen))
    before = await _balance(clients)
    r = await clients.get(f"/call/{EP}?aweme_id=7&count=5")
    assert r.status_code == 200, r.text
    assert r.json() == VENDOR_BODY, "the vendor's body, byte-for-byte the fixture's data"
    assert r.headers["X-Treg-Served-Via"] == "overflow:orthogonal"
    assert "X-Treg-Result-State" not in r.headers
    assert r.headers["X-Treg-Cost-Micro"] == "3000", "the aggregator's real price, 0% markup"
    assert before - await _balance(clients) == 3_000
    # the aggregator saw the SAME vendor request, wrapped
    assert len(seen) == 1 and seen[0].json == {"api": "tikhub", "path": EP_PATH, "query": {"aweme_id": "7", "count": "5"}}
    assert seen[0].headers["Authorization"] == "Bearer ORTH-KEY"
    assert await _holds() == [], "both holds closed"
    entries = await _rows(LedgerEntry)
    kinds = sorted((e.kind, e.call_id or "") for e in entries if e.kind != "grant")
    parent = r.headers["X-Treg-Call-Id"]
    assert kinds == sorted([("reserve", parent), ("release", parent), ("reserve", f"{parent}:overflow"), ("settle", f"{parent}:overflow")])
    settle = next(e for e in entries if e.kind == "settle")
    assert settle.meta["cost_source"] == "aggregator" and settle.meta["served_via"] == "overflow:orthogonal"
    spend = await _rows(OverflowSpend)
    assert len(spend) == 1 and spend[0].aggregator == "orthogonal" and spend[0].calls == 1 and spend[0].cost_micro == 3_000
    assert spend[0].delta_micro == 3_000 - EP_MICRO
    await audit.drain()
    rows = (await clients.get("/calls")).json()
    mine = [x for x in rows if x["tool_name"] == EP]
    assert len(mine) == 2, "primary attempt + child, sharing call_ref"
    tiers = {x.get("credential_tier") for x in mine}
    assert tiers == {"platform", "platform-overflow"}
    [line] = request_log()
    assert (line["status"], line["credential_tier"], line["refused_by"]) == (200, "platform-overflow", None)


@pytest.mark.parametrize("endpoint,operation,params,price,unit", [
    ("pdl.people.enrich", "person_enrich", {"email": "sean@peopledatalabs.com"}, 280_000, "call"),
    ("pdl.companies.enrich", "company_enrich", {"website": "peopledatalabs.com"}, 100_000, "call"),
    ("pdl.companies.search", "company_search", {"sql": "SELECT * FROM company WHERE name='people data labs'", "size": "1"}, 100_000, "result"),
])
async def test_pdl_operation_quota_402_uses_monid_for_eligible_routes(
    clients: AsyncClient, overflow_on, monkeypatch, endpoint, operation, params, price, unit,
):
    monkeypatch.setenv("TREG_PLATFORM_KEY_PDL", "PLATFORM-PDL-KEY")
    monkeypatch.setenv("TREG_PLATFORM_PROVIDERS", get_settings().platform_providers + ",pdl")
    get_settings.cache_clear()
    path = "/" + endpoint.split(".")[1].replace("people", "person").replace("companies", "company")
    path += "/" + endpoint.split(".")[2]
    async with session_maker() as db:
        db.add(OverflowRoute(endpoint_id=endpoint, aggregator="monid", provider="pdl", method="GET", path=path,
                             agg_slug="pdl", agg_path="/v5" + path, agg_price_micro=price, agg_unit=unit,
                             ratio=1.0, enabled=True, last_verified_at=utcnow_naive()))
        await db.commit()
    routes_view.invalidate()
    capacity_view.invalidate()
    exhausted = json.dumps({"status": 402, "error": {"message":
        f"You have hit your account maximum for {operation} (all matches used)"}}).encode()
    monkeypatch.setattr(call_service, "relay", _fake_relay(402, exhausted))
    output = {"data": [{"id": "company"}], "total": 1} if unit == "result" else {"id": "matched"}
    envelope = {"runId": "pdl-test", "status": "COMPLETED", "output": output,
                "providerResponse": {"httpStatus": 200},
                "billing": {"reportedCost": {"value": price, "unit": "MICRO_DOLLAR"}}}
    seen = []
    monkeypatch.setattr(O, "_send", _orthogonal([(200, envelope)], seen))

    response = await clients.get(f"/call/{endpoint}", params=params)

    assert response.status_code == 200, response.text
    assert response.json() == output
    assert response.headers["X-Treg-Served-Via"] == "overflow:monid"
    assert response.headers["X-Treg-Cost-Micro"] == str(price)
    assert len(seen) == 1
    assert seen[0].json["endpoint"] == "/v5" + path
    assert seen[0].json["input"]["queryParams"] == {}
    assert seen[0].json["input"]["body"] == {k: int(v) if k == "size" else v for k, v in params.items()}
    assert await _holds() == []


async def test_overflow_budget_reconciles_the_estimate_to_the_actual_cost(
    clients: AsyncClient, overflow_on, monkeypatch,
):
    await _route(price_micro=3_000)
    monkeypatch.setattr(call_service, "relay", _fake_relay(402, b'{"detail":"out"}'))
    seen = []
    envelope = {"success": True, "data": VENDOR_BODY, "priceCents": 0.25}
    monkeypatch.setattr(O, "_send", _orthogonal([(200, envelope)], seen))

    response = await clients.get(f"/call/{EP}?aweme_id=7")

    assert response.status_code == 200
    assert response.headers["X-Treg-Cost-Micro"] == "2500"
    spend = await _rows(OverflowSpend)
    assert len(spend) == 1
    assert (spend[0].calls, spend[0].cost_micro) == (1, 2_500)


async def test_overflow_substitutes_consumed_path_params_before_calling_aggregator(
    clients: AsyncClient, overflow_on, monkeypatch,
):
    endpoint = "predictleads.companies.enrich"
    monkeypatch.setenv("TREG_PLATFORM_KEY_PREDICTLEADS", "TEST-PREDICTLEADS-KEY")
    monkeypatch.setenv(
        "TREG_PLATFORM_PROVIDERS", "tikhub,scrapecreators,dataforseo,brightdata,predictleads",
    )
    get_settings.cache_clear()
    async with session_maker() as db:
        db.add(OverflowRoute(
            endpoint_id=endpoint, aggregator="orthogonal", provider="predictleads", method="GET",
            path="/companies/{id_or_domain}", agg_slug="predictleads",
            agg_path="/v3/companies/{id_or_domain}", agg_price_micro=40_000, agg_unit="call",
            ratio=1.0, enabled=True, last_verified_at=utcnow_naive(),
        ))
        await db.commit()
    routes_view.invalidate()
    capacity_view.invalidate()
    monkeypatch.setattr(call_service, "relay", _fake_relay(402, b'{"detail":"Insufficient balance"}'))
    seen = []
    envelope = {"success": True, "data": VENDOR_BODY, "priceCents": 4.0}
    monkeypatch.setattr(O, "_send", _orthogonal([(200, envelope)], seen))

    r = await clients.get(f"/call/{endpoint}?id_or_domain=stripe.com")

    assert r.status_code == 200, r.text
    assert len(seen) == 1
    assert seen[0].json["path"] == "/v3/companies/stripe.com"
    assert "{" not in seen[0].json["path"] and "}" not in seen[0].json["path"]
    assert "query" not in seen[0].json


async def test_aggregator_402_releases_the_child_marks_it_unhealthy_and_answers_a_typed_503(
    clients: AsyncClient, overflow_on, monkeypatch,
):
    await _route()
    async with session_maker() as db:  # a second route exists; it must NOT be tried
        db.add(OverflowRoute(endpoint_id=EP, aggregator="monid", provider="tikhub", method="GET", path=EP_PATH,
                             agg_slug="tikhub", agg_path=EP_PATH, agg_price_micro=2_000, agg_unit="call",
                             ratio=2.0, enabled=True, last_verified_at=utcnow_naive()))
        await db.commit()
    routes_view.invalidate()
    monkeypatch.setattr(call_service, "relay", _fake_relay(402, b"out"))
    seen = []
    monkeypatch.setattr(O, "_send", _orthogonal([(402, {"success": False, "error": "insufficient balance"})], seen))
    before = await _balance(clients)
    r = await clients.get(f"/call/{EP}?aweme_id=7")
    assert r.status_code == 503 and r.json()["detail"]["error"] == "provider_capacity_unavailable"
    assert r.headers["X-Treg-Error"] == "1" and r.headers.get("X-Treg-Cost-Micro") in (None, "0")
    assert await _balance(clients) == before and await _holds() == []
    assert len(seen) == 1, "one hop: the second aggregator is never contacted"
    async with session_maker() as db:
        lock = Lock.from_json(await ratestore.kv_get(db, LOCK_NS, "overflow:orthogonal"))
    assert lock.is_active()
    # …and the next call skips the unhealthy aggregator and uses Monid (no manual reload: the
    # strike invalidated this process's view)
    monid_ok = {"runId": "r", "status": "COMPLETED", "output": VENDOR_BODY, "providerResponse": {"httpStatus": 200},
                "billing": {"reportedCost": {"value": 2000, "unit": "MICRO_DOLLAR"}}}
    monkeypatch.setattr(O, "_send", _orthogonal([(200, monid_ok)], seen))
    r2 = await clients.get(f"/call/{EP}?aweme_id=7")
    assert r2.status_code == 200 and r2.headers["X-Treg-Served-Via"] == "overflow:monid"
    assert seen[-1].json["provider"] == "tikhub" and r2.headers["X-Treg-Cost-Micro"] == "2000"


async def test_contract_refusal_falls_back_to_treg_capacity_refusal(clients: AsyncClient, overflow_on, monkeypatch):
    await _route()
    monkeypatch.setattr(call_service, "relay", _fake_relay(402, b'{"detail":"nope"}'))
    seen = []
    monkeypatch.setattr(O, "_send", _orthogonal([(400, {"success": False, "error": "x",
                                                        "_orthogonal": {"error": "orthogonal_endpoint_contract", "message": "company required"}})], seen))
    before = await _balance(clients)
    r = await clients.get(f"/call/{EP}?aweme_id=7")
    assert r.status_code == 503 and r.json()["detail"]["error"] == "provider_capacity_unavailable" and "nope" not in r.text
    assert await _balance(clients) == before and await _holds() == []


async def test_adapter_parse_crash_falls_back_to_capacity_refusal_and_releases_child_hold(
    clients: AsyncClient, overflow_on, monkeypatch,
):
    await _route()
    monkeypatch.setattr(call_service, "relay", _fake_relay(402, b'{"detail":"vendor out"}'))
    seen = []
    monkeypatch.setattr(
        O, "_send",
        _orthogonal([(200, {"success": True, "data": VENDOR_BODY, "priceCents": 0.3})], seen),
    )

    def crash_parse(status, body):
        raise RuntimeError("adapter parse crashed")

    monkeypatch.setattr(O.by_name("orthogonal"), "parse", crash_parse)

    response = await clients.get(f"/call/{EP}?aweme_id=7")

    assert response.status_code == 503
    assert response.json()["detail"]["error"] == "provider_capacity_unavailable"
    assert len(seen) == 1
    assert not any(hold.call_id.endswith(":overflow") for hold in await _holds())
    spend = await _rows(OverflowSpend)
    assert len(spend) == 1
    assert (spend[0].calls, spend[0].cost_micro) == (1, 3_000)


async def test_request_error_after_send_preserves_unknown_budget_estimate(
    clients: AsyncClient, overflow_on, monkeypatch,
):
    await _route(price_micro=3_000)
    monkeypatch.setattr(call_service, "relay", _fake_relay(402, b'{"detail":"vendor out"}'))
    seen = []

    async def timeout_after_send(client, request):
        seen.append(request)
        raise httpx.ReadTimeout(
            "aggregator response timed out",
            request=httpx.Request(request.method, request.url),
        )

    monkeypatch.setattr(O, "_send", timeout_after_send)

    response = await clients.get(f"/call/{EP}?aweme_id=7")

    assert response.status_code == 503
    assert len(seen) == 1
    assert await _holds() == []
    spend = await _rows(OverflowSpend)
    assert len(spend) == 1
    assert (spend[0].calls, spend[0].cost_micro) == (1, 3_000)


async def test_vendor_500_cost_reported_by_aggregator_is_counted_in_daily_spend(
    clients: AsyncClient, overflow_on, monkeypatch, posthog_events,
):
    await _route(price_micro=3_000)
    monkeypatch.setattr(call_service, "relay", _fake_relay(402, b'{"detail":"out"}'))
    seen = []
    envelope = {
        "success": False,
        "error": "upstream returned status 500",
        "data": {"error": "vendor failed"},
        "priceCents": 0.3,
    }
    monkeypatch.setattr(O, "_send", _orthogonal([(500, envelope)], seen))

    response = await clients.get(f"/call/{EP}?aweme_id=7")

    assert response.status_code == 500
    event, = await posthog_events()
    p = event["properties"]
    assert (p["status_code"], p["tier"], p["outcome"]) == (500, "platform-overflow", "vendor_error")
    assert (p["result_state"], p["result_reason"], p["hit"]) == ("error", "http_error", None)
    spend = await _rows(OverflowSpend)
    assert len(spend) == 1
    assert (spend[0].calls, spend[0].cost_micro) == (1, 3_000)


@asynccontextmanager
async def _budget_row_locked():
    """Another process's transaction keeping today's budget row locked."""
    async with session_maker() as db:
        await db.execute(select(OverflowSpend).with_for_update())
        yield


@pytest.mark.skipif(infra_db._is_sqlite, reason="needs row locks")
async def test_the_child_settles_while_the_budget_row_is_locked(clients: AsyncClient, overflow_on, monkeypatch):
    """The settle holds the team's money lease and balance row, so it must not wait for a row
    every team's overflow shares."""
    await _route(price_micro=3_000)
    monkeypatch.setattr(call_service, "relay", _fake_relay(402, b'{"detail":"out"}'))
    answered, unlock = asyncio.Event(), asyncio.Event()

    async def lock_the_row():
        async with _budget_row_locked():
            answered.set()
            await unlock.wait()

    lockers = []

    async def send(client, request):
        lockers.append(asyncio.create_task(lock_the_row()))
        await answered.wait()
        return httpx.Response(200, json={"success": True, "data": VENDOR_BODY, "priceCents": 0.25},
                              request=httpx.Request(request.method, request.url))

    monkeypatch.setattr(O, "_send", send)
    call = asyncio.create_task(clients.get(f"/call/{EP}?aweme_id=7"))
    try:
        await answered.wait()
        # The answer, already settled, does not wait for the budget correction either: the
        # router and the idempotency record need it as it is.
        async with asyncio.timeout(1):
            response = await asyncio.shield(call)
        assert response.status_code == 200 and response.headers["X-Treg-Cost-Micro"] == "2500"
        assert await _holds() == []
    finally:
        unlock.set()
        await asyncio.gather(*lockers)
        response = await call
    assert response.status_code == 200
    [spend] = await _rows(OverflowSpend)
    assert (spend.calls, spend.cost_micro) == (1, 2_500)


@pytest.mark.skipif(infra_db._is_sqlite, reason="needs row locks")
async def test_a_burst_on_a_locked_budget_row_gets_the_429_and_spares_the_pool(
    clients: AsyncClient, overflow_on, monkeypatch,
):
    await _route(price_micro=3_000)
    monkeypatch.setattr(O, "_trigger", lambda *_: "burst")
    monkeypatch.setattr(call_service, "relay", _fake_relay(429, b'{"detail":"Too many requests"}'))
    seen = []
    monkeypatch.setattr(O, "_send", _orthogonal(
        [(200, {"success": True, "data": VENDOR_BODY, "priceCents": 0.3})], seen))
    async with session_maker() as db:
        await add_in_transaction(db, "orthogonal", 0, 0, calls=0)
        await db.commit()
    waiting_peak = 0

    async def watch():
        nonlocal waiting_peak
        while True:
            async with session_maker() as db:
                waiting = (await db.execute(text(
                    "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() "
                    "AND wait_event_type = 'Lock' AND query LIKE '%overflowspend%'"))).scalar_one()
            waiting_peak = max(waiting_peak, waiting)
            await asyncio.sleep(0.02)

    async with _budget_row_locked():
        watcher = asyncio.create_task(watch())
        started = asyncio.get_running_loop().time()
        try:
            async with asyncio.timeout(10):
                answers = await asyncio.gather(
                    *(clients.get(f"/call/{EP}?aweme_id={i}") for i in range(20)))
            took = asyncio.get_running_loop().time() - started
        finally:
            watcher.cancel()
    assert {r.status_code for r in answers} == {429} and seen == []
    assert took < 4, "no call queues for the row"
    assert waiting_peak == 1, "one connection at a time waits for the row"
    assert await _holds() == []
    # the row is free again: the next call is served at once, nothing lingers
    r = await clients.get(f"/call/{EP}?aweme_id=99")
    assert r.status_code == 200 and r.headers["X-Treg-Served-Via"] == "overflow:orthogonal"
    [spend] = await _rows(OverflowSpend)
    assert (spend.calls, spend.cost_micro) == (1, 3_000)


@pytest.mark.skipif(infra_db._is_sqlite, reason="needs row locks")
async def test_a_spent_budget_is_refused_without_waiting_for_the_row(clients: AsyncClient):
    async with session_maker() as db:
        await add_in_transaction(db, "orthogonal", 4_000, 0)
        await db.commit()
    async with _budget_row_locked():
        async with asyncio.timeout(0.2):
            assert await overflow_budget.take("orthogonal", 3_000, 0, 4_000) is None


@pytest.mark.skipif(infra_db._is_sqlite, reason="needs row locks")
async def test_a_claim_cancelled_while_writing_a_waiting_refund_puts_it_back(
    clients: AsyncClient, monkeypatch,
):
    monkeypatch.setattr(overflow_budget, "RETRY_FIRST_S", 30)  # the flusher stays out of the way
    claim = await overflow_budget.take("orthogonal", 3_000, 0, 3_000)

    def no_connection():
        raise PoolTimeoutError("pool exhausted")

    with monkeypatch.context() as broken:
        broken.setattr(overflow_budget, "session_maker", no_connection)
        overflow_budget.close(claim)
        await overflow_budget.drain()  # the refund could not be written and waits
    async with _budget_row_locked():
        taking = asyncio.create_task(overflow_budget.take("orthogonal", 3_000, 0, 3_000))
        await asyncio.sleep(0.1)  # writing the refund, waiting for the row
        taking.cancel()
        with pytest.raises(asyncio.CancelledError):
            await taking
    assert await overflow_budget.take("orthogonal", 3_000, 0, 3_000) is not None
    [spend] = await _rows(OverflowSpend)
    assert (spend.calls, spend.cost_micro) == (0, 3_000)


async def test_an_unwritten_overspend_refuses_the_next_claim(clients: AsyncClient, monkeypatch):
    """The row reads too low while a correction that adds spend waits: no claim is decided on it."""
    claim = await overflow_budget.take("orthogonal", 18_000, 0, 36_000)
    claim.outbound, claim.actual_micro = True, 36_000

    async def row_busy(*args, **kwargs):
        raise RuntimeError("row busy")

    with monkeypatch.context() as broken:
        broken.setattr(overflow_budget.overflow_spend_ledger, "add_in_transaction", row_busy)
        overflow_budget.close(claim)
        await overflow_budget.drain()
        assert await overflow_budget.take("orthogonal", 18_000, 0, 36_000) is None
    [spend] = await _rows(OverflowSpend)
    assert (spend.calls, spend.cost_micro) == (1, 36_000), "written by the flusher's retry"
    assert await overflow_budget.take("orthogonal", 1, 0, 36_000) is None


@pytest.mark.skipif(infra_db._is_sqlite, reason="needs row locks")
async def test_another_process_sees_an_overspend_once_the_row_frees(clients: AsyncClient):
    """Another process cannot see this one's queue: the correction is retried until written,
    without waiting for this process's next call, and it waits in the row's lock queue, so it is
    written before any claim made once the row frees."""
    claim = await overflow_budget.take("orthogonal", 18_000, 0, 36_000)
    claim.outbound, claim.actual_micro = True, 36_000
    async with _budget_row_locked():
        overflow_budget.close(claim)
        await asyncio.sleep(1.25)  # longer than any short lock wait
    # Worker B claims the moment the row frees: A's correction is already in the row's queue.
    worker_a = dict(overflow_budget._writers)
    overflow_budget._writers.clear()  # worker B
    try:
        assert await overflow_budget.take("orthogonal", 18_000, 0, 36_000) is None
    finally:
        overflow_budget._writers.clear()
        overflow_budget._writers.update(worker_a)
    [spend] = await _rows(OverflowSpend)
    assert (spend.calls, spend.cost_micro) == (1, 36_000)


@pytest.mark.skipif(infra_db._is_sqlite, reason="needs row locks")
async def test_a_lock_on_one_aggregators_row_holds_up_nothing_of_another(clients: AsyncClient):
    """Monid's claims and corrections go on while only Orthogonal's row is locked."""
    async with session_maker() as db:
        await add_in_transaction(db, "orthogonal", 0, 0, calls=0)
        await db.commit()
    stuck = await overflow_budget.take("orthogonal", 1_000, 0, 100_000)
    monid = await overflow_budget.take("monid", 18_000, 0, 36_000)
    monid.outbound, monid.actual_micro = True, 36_000
    async with session_maker() as db:
        await db.execute(select(OverflowSpend).where(OverflowSpend.aggregator == "orthogonal")
                         .with_for_update())
        overflow_budget.close(stuck)  # its correction waits for orthogonal's row
        await asyncio.sleep(0.1)
        overflow_budget.close(monid)
        async with asyncio.timeout(1):
            while True:
                async with session_maker() as reader:
                    row = await reader.get(OverflowSpend, ("monid", monid.day),
                                           populate_existing=True)
                if row.cost_micro == 36_000:
                    break
                await asyncio.sleep(0.02)
        async with asyncio.timeout(1):
            assert await overflow_budget.take("monid", 1, 0, 100_000) is not None
            assert await overflow_budget.take("monid", 18_000, 0, 36_000) is None


async def test_a_correction_that_cannot_be_written_is_retried_until_it_is(
    clients: AsyncClient, monkeypatch,
):
    first = await overflow_budget.take("orthogonal", 3_000, 0, 10_000)
    second = await overflow_budget.take("orthogonal", 4_000, 0, 10_000)
    second.outbound, second.actual_micro = True, 1_000

    def no_connection():
        raise PoolTimeoutError("pool exhausted")

    with monkeypatch.context() as broken:
        broken.setattr(overflow_budget, "session_maker", no_connection)
        overflow_budget.close(first)
        await asyncio.sleep(0)  # the flusher fails at once
        await overflow_budget.drain()
        assert await overflow_budget.take("orthogonal", 1, 0, 10_000) is None
    [spend] = await _rows(OverflowSpend)
    assert spend.cost_micro == 4_000, "retried without another call"
    overflow_budget.close(second)
    [spend] = await _rows(OverflowSpend)
    assert (spend.calls, spend.cost_micro) == (1, 1_000)


async def test_a_correction_lost_at_the_ceiling_is_written_by_the_next_claim(
    clients: AsyncClient, monkeypatch,
):
    """No claim fits until the give-back lands, so a claim must write it: otherwise overflow stays
    off for the rest of the day after the database has recovered."""
    monkeypatch.setattr(overflow_budget, "RETRY_FIRST_S", 30)  # only the claim can write it
    claim = await overflow_budget.take("orthogonal", 3_000, 0, 3_000)

    def no_connection():
        raise PoolTimeoutError("pool exhausted")

    with monkeypatch.context() as broken:
        broken.setattr(overflow_budget, "session_maker", no_connection)
        overflow_budget.close(claim)
        await overflow_budget.drain()
    assert await overflow_budget.take("orthogonal", 3_000, 0, 3_000) is not None
    [spend] = await _rows(OverflowSpend)
    assert (spend.calls, spend.cost_micro) == (0, 3_000)


async def test_concurrent_claims_stay_within_the_budget(clients: AsyncClient, monkeypatch):
    monkeypatch.setattr(overflow_budget, "TAKE_WAIT_S", 5)
    claims = await asyncio.gather(*(overflow_budget.take("orthogonal", 3_000, 0, 10_000)
                                    for _ in range(12)))
    assert sum(claim is not None for claim in claims) == 3
    for claim in claims:
        if claim is not None:
            overflow_budget.close(claim)
    [spend] = await _rows(OverflowSpend)
    assert (spend.calls, spend.cost_micro) == (0, 0)


async def test_budget_crossing_skips_overflow(clients: AsyncClient, overflow_on, monkeypatch):
    await _route(price_micro=3_000)
    monkeypatch.setenv("TREG_OVERFLOW_DAILY_BUDGET_USD", "0.004")
    get_settings.cache_clear()
    async with session_maker() as db:
        await add_in_transaction(db, "orthogonal", 2_000, 0)
        await db.commit()
    monkeypatch.setattr(call_service, "relay", _fake_relay(402, b"out"))
    seen = []
    monkeypatch.setattr(O, "_send", _orthogonal([(200, {})], seen))
    r = await clients.get(f"/call/{EP}?aweme_id=7")
    assert r.status_code == 503 and r.json()["detail"]["error"] == "provider_capacity_unavailable" and seen == [] and await _holds() == []


async def test_caller_400_and_own_key_never_overflow(clients: AsyncClient, overflow_on, monkeypatch,
                                                     no_own_key_fallback):
    await _route()
    seen = []
    monkeypatch.setattr(O, "_send", _orthogonal([(200, {})], seen))
    monkeypatch.setattr(call_service, "relay", _fake_relay(400, b'{"detail":"bad id"}'))
    assert (await clients.get(f"/call/{EP}?aweme_id=7")).status_code == 400
    monkeypatch.setattr(call_service, "relay", _fake_relay(402, b"out"))
    await clients.post("/secrets", json={"name": "tikhub", "value": "MKKEY"})  # tier 2
    assert (await clients.get(f"/call/{EP}?aweme_id=7")).status_code == 402
    assert seen == []


async def test_shadow_mode_probes_records_spend_and_returns_the_capacity_refusal(clients: AsyncClient, overflow_on, monkeypatch):
    monkeypatch.setenv("TREG_OVERFLOW_MODE", "shadow")
    get_settings.cache_clear()
    await _route(price_micro=3_000)
    monkeypatch.setattr(call_service, "relay", _fake_relay(402, b'{"detail":"Insufficient balance"}'))
    seen = []
    monkeypatch.setattr(O, "_send", _orthogonal([(200, {"success": True, "data": VENDOR_BODY, "priceCents": 0.3})], seen))
    before = await _balance(clients)
    r = await clients.get(f"/call/{EP}?aweme_id=7")
    assert r.status_code == 503 and r.json()["detail"]["error"] == "provider_capacity_unavailable" and "X-Treg-Served-Via" not in r.headers
    assert len(seen) == 1 and await _balance(clients) == before and await _holds() == []
    spend = await _rows(OverflowSpend)
    assert len(spend) == 1 and spend[0].cost_micro == 3_000 and spend[0].calls == 1
    kinds = {e.kind for e in await _rows(LedgerEntry)}
    assert "settle" not in kinds, "shadow never charges"


async def test_cancellation_cleanup_releases_both_holds_exactly_once(clients: AsyncClient, overflow_on):
    from treg.domain import money as ledger
    from treg.application.call.settle import _finish_cancelled_call
    from treg.application.call.resolve import MarketplaceCall
    from treg.models import Tool
    org_id = (await clients.get("/orgs")).json()[0]["org_id"]
    async with session_maker() as db:
        await ledger.reserve_in_transaction(db, org_id, EP, 1_000, call_id="REF")
        await ledger.reserve_in_transaction(db, org_id, EP, 3_000, call_id="REF:overflow")
        await db.commit()
    assert len(await _holds()) == 2
    mk = MarketplaceCall(tool=Tool(org_id=org_id, name=EP, owner="x", base_url="https://x", host="x"),
                         upstream="https://x", consumed=set(), endpoint_id=EP, provider="tikhub",
                         tier="platform", estimate_micro=1_000, call_id="REF",
                         payer_org_id=org_id, reserved_micro=1_000)
    await _finish_cancelled_call(None, mk, "REF")
    assert await _holds() == []
    releases = [e for e in await _rows(LedgerEntry) if e.kind == "release"]
    assert sorted(e.call_id for e in releases) == ["REF", "REF:overflow"]
    await _finish_cancelled_call(None, mk, "REF")  # again: nothing to release, nothing breaks
    assert len([e for e in await _rows(LedgerEntry) if e.kind == "release"]) == 2


def _exhaust_tikhub():
    now = utcnow_naive()
    return LatestState(
        "tikhub", 0.0, "USD", now, "exact", exhausted_until=now + timedelta(hours=1),
        health="exhausted",
    )


async def _watch_cancel(monkeypatch):
    """Record the parent payer and the trusted org the real cancel path actually used."""
    observed: dict = {}
    original = call_service.finish_cancelled_call

    async def spy(claim, mk, call_ref, response=None, *, trusted_org_id=None, **kwargs):
        observed["payer_org_id"] = None if mk is None else mk.payer_org_id
        observed["trusted_org_id"] = trusted_org_id
        return await original(claim, mk, call_ref, response, trusted_org_id=trusted_org_id, **kwargs)

    monkeypatch.setattr(call_service, "finish_cancelled_call", spy)
    return observed


async def test_skip_direct_cancel_releases_the_child_hold_without_a_parent_payer(
    clients: AsyncClient, overflow_on, monkeypatch,
):
    """Empty parent payer, real skip-direct path. The test must not invent that payer."""
    await _route(price_micro=3_000)
    state = _exhaust_tikhub()
    async with session_maker() as db:
        await ratestore.kv_put(db, STATE_NS, "tikhub", state.to_json(), ttl_s=3600)
        await db.commit()
    capacity_view.invalidate()
    org_id = (await clients.get("/orgs")).json()[0]["org_id"]

    async def never(*_a, **_k):
        raise AssertionError("the direct relay must not run")

    async def cancelled(_client, _req):
        raise asyncio.CancelledError()

    monkeypatch.setattr(call_service, "relay", never)
    monkeypatch.setattr(O, "_send", cancelled)
    observed = await _watch_cancel(monkeypatch)
    before = await _balance(clients)
    with pytest.raises(asyncio.CancelledError):
        await clients.get(f"/call/{EP}?aweme_id=skip-direct-cancel")
    assert observed["payer_org_id"] is None
    assert observed["trusted_org_id"] == org_id
    assert await _balance(clients) == before
    assert await _holds() == []
    entries = [e for e in await _rows(LedgerEntry) if e.kind != "grant"]
    assert len(entries) == 2
    overflow_id = next(e.call_id for e in entries if e.kind == "reserve")
    assert overflow_id.endswith(":overflow")
    assert sorted((e.kind, e.call_id) for e in entries) == [
        ("release", overflow_id), ("reserve", overflow_id),
    ]
    assert not any(e.call_id == overflow_id.removesuffix(":overflow") for e in entries)


async def test_overflow_cancel_uses_the_trusted_caller_for_both_holds(
    clients: AsyncClient, overflow_on, monkeypatch,
):
    """Parent reserve captures the caller. This test does not construct a payer."""
    await _route(price_micro=3_000)
    org_id = (await clients.get("/orgs")).json()[0]["org_id"]
    monkeypatch.setattr(call_service, "relay", _fake_relay(402, b'{"detail":"Insufficient balance"}'))

    async def cancelled(_client, _req):
        raise asyncio.CancelledError()

    monkeypatch.setattr(O, "_send", cancelled)
    observed = await _watch_cancel(monkeypatch)
    before = await _balance(clients)
    with pytest.raises(asyncio.CancelledError):
        await clients.get(f"/call/{EP}?aweme_id=trusted-cancel")
    assert observed["trusted_org_id"] == org_id
    assert observed["payer_org_id"] == org_id
    assert await _balance(clients) == before
    assert await _holds() == []
    entries = [e for e in await _rows(LedgerEntry) if e.kind != "grant"]
    ids = {e.call_id for e in entries}
    assert len(ids) == 2
    parent = next(call_id for call_id in ids if not str(call_id).endswith(":overflow"))
    assert sorted((e.kind, e.call_id) for e in entries) == sorted([
        ("reserve", parent), ("release", parent),
        ("reserve", f"{parent}:overflow"), ("release", f"{parent}:overflow"),
    ])


async def test_an_exhausted_account_with_a_route_skips_the_direct_attempt(clients: AsyncClient, overflow_on, monkeypatch,
                                                                          request_log):
    """The ladder (plan §4): view says exhausted → no direct attempt, no parent hold → child cycle."""
    await _route(price_micro=3_000)
    now = utcnow_naive()
    from datetime import timedelta
    async with session_maker() as db:
        await ratestore.kv_put(db, STATE_NS, "tikhub", LatestState(
            "tikhub", 0.0, "USD", now, "exact", exhausted_until=now + timedelta(hours=1), health="exhausted").to_json(), ttl_s=3600)
        await db.commit()
    capacity_view.invalidate()
    direct = []
    async def never(*a, **k):
        direct.append(1)
        raise AssertionError("the direct relay must not run")
    monkeypatch.setattr(call_service, "relay", never)
    seen = []
    monkeypatch.setattr(O, "_send", _orthogonal([(200, {"success": True, "data": VENDOR_BODY, "priceCents": 0.3})], seen))
    before = await _balance(clients)
    r = await clients.get(f"/call/{EP}?aweme_id=7", headers={"Idempotency-Key": "k1"})
    assert r.status_code == 200 and r.headers["X-Treg-Served-Via"] == "overflow:orthogonal", r.text
    assert direct == [] and len(seen) == 1
    assert before - await _balance(clients) == 3_000 and await _holds() == []
    parent = r.headers["X-Treg-Call-Id"]
    kinds = sorted((e.kind, e.call_id or "") for e in await _rows(LedgerEntry) if e.kind != "grant")
    assert kinds == [("reserve", f"{parent}:overflow"), ("settle", f"{parent}:overflow")], "no parent hold at all"
    [line] = request_log()
    assert (line["provider"], line["credential_tier"], line["refused_by"]) == ("tikhub", "platform-overflow", None), \
        "an answered request is not a capacity refusal"
    replay = await clients.get(f"/call/{EP}?aweme_id=7", headers={"Idempotency-Key": "k1"})
    assert replay.status_code == 200 and replay.headers.get("X-Treg-Idempotent-Replay") == "true"
    assert len(seen) == 1, "the replay never touched the aggregator"


async def test_skip_direct_budget_reservation_crash_falls_back_to_typed_capacity_503(
    clients: AsyncClient, overflow_on, monkeypatch,
):
    from datetime import timedelta

    await _route(price_micro=3_000)
    now = utcnow_naive()
    async with session_maker() as db:
        await ratestore.kv_put(db, STATE_NS, "tikhub", LatestState(
            "tikhub", 0.0, "USD", now, "exact", exhausted_until=now + timedelta(hours=1),
            health="exhausted",
        ).to_json(), ttl_s=3600)
        await db.commit()
    capacity_view.invalidate()

    async def crash_reservation(db, aggregator, estimate_micro, cap_micro, *, day=None):
        raise RuntimeError("budget reservation crashed")

    monkeypatch.setattr(O.overflow_budget.overflow_spend_ledger, "reserve_in_transaction", crash_reservation)

    response = await clients.get(f"/call/{EP}?aweme_id=7")

    assert response.status_code == 503
    assert response.json()["detail"]["error"] == "provider_capacity_unavailable"
    assert await _holds() == []


async def test_an_exhausted_account_without_a_route_is_still_the_typed_503(clients: AsyncClient, overflow_on):
    from datetime import timedelta
    now = utcnow_naive()
    async with session_maker() as db:
        await ratestore.kv_put(db, STATE_NS, "tikhub", LatestState(
            "tikhub", 0.0, "USD", now, "exact", exhausted_until=now + timedelta(hours=1), health="exhausted").to_json(), ttl_s=3600)
        await db.commit()
    capacity_view.invalidate()
    routes_view.invalidate()
    r = await clients.get(f"/call/{EP}?aweme_id=7")
    assert r.status_code == 503 and r.json()["detail"]["error"] == "provider_capacity_unavailable"
    assert await _holds() == []


async def test_org_opt_out_is_honoured_before_any_aggregator_is_contacted(clients: AsyncClient, overflow_on, monkeypatch):
    await _route()
    org_id = (await clients.get("/orgs")).json()[0]["org_id"]
    assert (await clients.get(f"/orgs/{org_id}/settings")).json()["platform_overflow"] is True
    r = await clients.patch(f"/orgs/{org_id}/settings", json={"platform_overflow": False})
    assert r.status_code == 200, r.text
    assert (await clients.get(f"/orgs/{org_id}/settings")).json()["platform_overflow"] is False
    monkeypatch.setattr(call_service, "relay", _fake_relay(402, b'{"detail":"Insufficient balance"}'))
    seen = []
    monkeypatch.setattr(O, "_send", _orthogonal([(200, {"success": True, "data": VENDOR_BODY, "priceCents": 0.3})], seen))
    r = await clients.get(f"/call/{EP}?aweme_id=7")
    assert r.status_code == 503 and r.json()["detail"]["error"] == "provider_capacity_unavailable" and seen == [] and await _holds() == []
    # exhausted view + route: the opted-out team gets the typed 503, not a relay
    from datetime import timedelta
    now = utcnow_naive()
    async with session_maker() as db:
        await ratestore.kv_put(db, STATE_NS, "tikhub", LatestState(
            "tikhub", 0.0, "USD", now, "exact", exhausted_until=now + timedelta(hours=1), health="exhausted").to_json(), ttl_s=3600)
        await db.commit()
    capacity_view.invalidate()
    r = await clients.get(f"/call/{EP}?aweme_id=7")
    assert r.status_code == 503 and seen == []
    # …and back on: served
    await clients.patch(f"/orgs/{org_id}/settings", json={"platform_overflow": True})
    r = await clients.get(f"/call/{EP}?aweme_id=7")
    assert r.status_code == 200 and r.headers["X-Treg-Served-Via"] == "overflow:orthogonal" and len(seen) == 1


async def test_child_with_no_reported_cost_settles_at_the_aggregator_reserve(
    clients: AsyncClient, overflow_on, monkeypatch,
):
    """The child carries its own settlement basis. An aggregator answer without a price settles at
    the aggregator reserve, never at the parent's direct price (a regression the basis refactor
    introduced and the review caught)."""
    await _route(price_micro=3_000)
    monkeypatch.setattr(call_service, "relay", _fake_relay(402, b'{"detail":"out"}'))
    envelope = {"success": True, "data": VENDOR_BODY}  # no priceCents, no billing block
    monkeypatch.setattr(O, "_send", _orthogonal([(200, envelope)], []))
    before = await _balance(clients)
    response = await clients.get(f"/call/{EP}?aweme_id=7")
    assert response.status_code == 200
    assert response.headers["X-Treg-Cost-Micro"] == "3000"
    assert before - await _balance(clients) == 3_000
    assert 3_000 != EP_MICRO, "the fixture must price the aggregator differently from direct"


# --- Apollo: "out of credits" is a 422, not a 402 -----------------------------------------------

APOLLO_EP = "apollo.people.enrich"           # POST /people/match, 1 credit = $0.026 per hit
APOLLO_PATH = "/people/match"
APOLLO_PERSON = {"person": {"id": "p1", "name": "hashed", "email": "hashed"}, "request_id": 1}


async def test_apollo_out_of_credits_422_on_tier4_overflows_through_orthogonal(clients: AsyncClient, overflow_on, monkeypatch):
    await _route(endpoint_id=APOLLO_EP, provider="apollo", method="POST", path=APOLLO_PATH, price_micro=10_000, ratio=0.38)
    monkeypatch.setattr(call_service, "relay", _fake_relay(422, APOLLO_OUT_OF_CREDITS))
    seen = []
    envelope = {"success": True, "data": APOLLO_PERSON, "priceCents": 1.0, "requestId": "run_a",
                "billing": {"chargedPriceCents": 1.0}}
    monkeypatch.setattr(O, "_send", _orthogonal([(200, envelope)], seen))
    before = await _balance(clients)
    r = await clients.post(f"/call/{APOLLO_EP}", json={"email": "hashed@example.com"})
    assert r.status_code == 200, r.text
    assert r.json() == APOLLO_PERSON and r.headers["X-Treg-Served-Via"] == "overflow:orthogonal"
    assert r.headers["X-Treg-Cost-Micro"] == "10000" and before - await _balance(clients) == 10_000
    assert len(seen) == 1 and seen[0].json["api"] == "apollo" and seen[0].json["path"] == APOLLO_PATH
    assert seen[0].json["body"] == {"email": "hashed@example.com"}, "the caller's own request, relayed"
    assert await _holds() == []
    await audit.drain()
    mine = [x for x in (await clients.get("/calls")).json() if x["tool_name"] == APOLLO_EP]
    assert {x.get("credential_tier") for x in mine} == {"platform", "platform-overflow"}
    async with session_maker() as db:
        lock = Lock.from_json(await ratestore.kv_get(db, LOCK_NS, "apollo"))
    assert lock.strikes == 1 and not lock.is_active(), "the 422 was read as OUR account running dry: a strike, not the caller's mistake"


APOLLO_SEARCH = "apollo.companies.search"      # POST /mixed_companies/search, per_call: a 4xx is normally billable
APOLLO_SEARCH_PATH = "/mixed_companies/search"


async def test_apollo_out_of_credits_on_a_per_call_endpoint_is_never_billed_to_the_caller(clients: AsyncClient, platform_on, monkeypatch):
    """`per_call` bills a 422 as the caller's input error. Not this one: the table says it is OUR
    account, so the hold is released, and the caller pays nothing for treg's empty pool."""
    monkeypatch.setattr(call_service, "relay", _fake_relay(422, APOLLO_OUT_OF_CREDITS))
    before = await _balance(clients)
    r = await clients.post(f"/call/{APOLLO_SEARCH}", json={"q_organization_name": "x"})
    assert r.status_code == 503 and r.json()["detail"]["error"] == "provider_capacity_unavailable", "treg's account, not the caller's input"
    assert await _balance(clients) == before and await _holds() == []
    entries = [e for e in await _rows(LedgerEntry) if e.kind != "grant"]
    assert sorted(e.kind for e in entries) == ["release", "reserve"]
    assert next(e for e in entries if e.kind == "release").meta.get("reason") == "capacity_balance"


async def test_apollo_out_of_credits_on_a_per_call_endpoint_pays_the_aggregator_once(clients: AsyncClient, overflow_on, monkeypatch):
    await _route(endpoint_id=APOLLO_SEARCH, provider="apollo", method="POST", path=APOLLO_SEARCH_PATH, price_micro=10_000, ratio=0.38)
    monkeypatch.setattr(call_service, "relay", _fake_relay(422, APOLLO_OUT_OF_CREDITS))
    seen = []
    envelope = {"success": True, "data": {"organizations": [{"id": "o1"}]}, "priceCents": 1.0, "requestId": "run_b",
                "billing": {"chargedPriceCents": 1.0}}
    monkeypatch.setattr(O, "_send", _orthogonal([(200, envelope)], seen))
    before = await _balance(clients)
    r = await clients.post(f"/call/{APOLLO_SEARCH}", json={"q_organization_name": "x"})
    assert r.status_code == 200 and r.headers["X-Treg-Served-Via"] == "overflow:orthogonal"
    assert before - await _balance(clients) == 10_000, "the aggregator's price once; the parent 422 was released, not settled"
    parent = r.headers["X-Treg-Call-Id"]
    kinds = sorted((e.kind, e.call_id or "") for e in await _rows(LedgerEntry) if e.kind != "grant")
    assert kinds == sorted([("reserve", parent), ("release", parent), ("reserve", f"{parent}:overflow"), ("settle", f"{parent}:overflow")])


async def test_aggregator_relaying_the_vendors_own_out_of_credits_dialect_is_the_aggregators_dry_account(
        clients: AsyncClient, overflow_on, monkeypatch):
    """Orthogonal's Apollo account can be empty too, and Apollo says so with a 422, not a 402. The
    child is released (never billed at the aggregator's price for a request no vendor served), the
    aggregator is marked unhealthy, and the caller gets the typed 503 - not a 422 served 'via'."""
    await _route(endpoint_id=APOLLO_SEARCH, provider="apollo", method="POST", path=APOLLO_SEARCH_PATH, price_micro=10_000, ratio=0.38)
    monkeypatch.setattr(call_service, "relay", _fake_relay(422, APOLLO_OUT_OF_CREDITS))
    seen = []
    relayed = {"success": False, "error": "Upstream returned status 422", "data": json.loads(APOLLO_OUT_OF_CREDITS),
               "priceCents": 1.0, "requestId": "run_c"}
    monkeypatch.setattr(O, "_send", _orthogonal([(422, relayed)], seen))
    before = await _balance(clients)
    r = await clients.post(f"/call/{APOLLO_SEARCH}", json={"q_organization_name": "x"})
    assert r.status_code == 503 and r.json()["detail"]["error"] == "provider_capacity_unavailable", r.text
    assert await _balance(clients) == before and await _holds() == []
    assert {e.kind for e in await _rows(LedgerEntry) if e.kind != "grant"} == {"reserve", "release"}
    async with session_maker() as db:
        lock = Lock.from_json(await ratestore.kv_get(db, LOCK_NS, "overflow:orthogonal:apollo"))
        whole = await ratestore.kv_get(db, LOCK_NS, "overflow:orthogonal")
    assert lock.is_active(), "the aggregator's own Apollo account is dry: skip it for a while"
    assert whole is None, "for Apollo only - hunter and lusha still overflow through Orthogonal"
    # ...and the next Apollo call honours the mark: Orthogonal is not contacted, the only route
    # is out, so treg's own refusal stands
    again = []
    monkeypatch.setattr(O, "_send", _orthogonal([], again))
    r2 = await clients.post(f"/call/{APOLLO_SEARCH}", json={"q_organization_name": "x"})
    assert r2.status_code == 503 and again == [] and "X-Treg-Served-Via" not in r2.headers


APOLLO_ROUTE = dict(endpoint_id=APOLLO_SEARCH, provider="apollo", method="POST", path=APOLLO_SEARCH_PATH,
                    price_micro=10_000, ratio=0.38)


@pytest.mark.parametrize("route,vendor,answer", [
    # Orthogonal's Apollo relay timed out ("timeout of 30000ms exceeded", a 5xx with no vendor
    # status) and the `malformed` strike used to take overflow:orthogonal offline for EVERY provider.
    (APOLLO_ROUTE, (422, APOLLO_OUT_OF_CREDITS),
     (500, {"success": False, "error": "timeout of 30000ms exceeded"})),
    # Apollo's daily cap on Orthogonal's Apollo account: the aggregator is dry for APOLLO only;
    # hunter, lusha and everyone else keep overflowing through it.
    (APOLLO_ROUTE, (422, APOLLO_OUT_OF_CREDITS),
     (429, {"success": False, "error": "Upstream returned status 429",
            "data": {"error": "You have exceeded the rate limit per day"}, "priceCents": 0})),
    # The aggregator is reachable and authenticated, but this vendor pool refuses access. Brake
    # only this pair so it is not retried on every call while unrelated pools remain available.
    ({"price_micro": 3_000}, (402, b'{"detail":"nope"}'),
     (403, {"success": False, "error": "Upstream returned status 403",
            "data": {"message": "No access to endpoint"}, "priceCents": 0})),
    # A plain 5xx on one vendor's relay.
    ({"price_micro": 3_000}, (402, b'{"detail":"nope"}'),
     (503, {"success": False, "error": "upstream gateway timeout"})),
], ids=["malformed-relay", "vendor-period-quota", "vendor-refusal", "orthogonal-5xx"])
async def test_a_failed_relay_marks_the_aggregator_for_that_vendor_only(
        clients: AsyncClient, overflow_on, monkeypatch, route, vendor, answer):
    """Only the aggregator's own key or account is out for everyone: the child is released, the
    caller is not charged, and only this vendor skips the aggregator for a while."""
    await _route(**route)
    provider = route.get("provider", "tikhub")
    monkeypatch.setattr(call_service, "relay", _fake_relay(*vendor))
    monkeypatch.setattr(O, "_send", _orthogonal([answer], []))
    before = await _balance(clients)
    if provider == "apollo":
        r = await clients.post(f"/call/{APOLLO_SEARCH}", json={"q_organization_name": "x"})
    else:
        r = await clients.get(f"/call/{EP}?aweme_id=7")
    assert r.status_code == 503 and r.json()["detail"]["error"] == "provider_capacity_unavailable"
    assert await _balance(clients) == before and await _holds() == []
    async with session_maker() as db:
        mine = Lock.from_json(await ratestore.kv_get(db, LOCK_NS, f"overflow:orthogonal:{provider}"))
    assert await _orthogonal_lock() is None and mine.is_active(), "one vendor's failure is not the aggregator's outage"


async def test_apollo_validation_422_is_the_callers_and_never_overflows(clients: AsyncClient, overflow_on, monkeypatch):
    await _route(endpoint_id=APOLLO_EP, provider="apollo", method="POST", path=APOLLO_PATH, price_micro=10_000, ratio=0.38)
    monkeypatch.setattr(call_service, "relay", _fake_relay(422, APOLLO_VALIDATION))
    seen = []
    monkeypatch.setattr(O, "_send", _orthogonal([], seen))
    r = await clients.post(f"/call/{APOLLO_EP}", json={})
    assert r.status_code == 422 and r.content == APOLLO_VALIDATION and seen == [], "relayed verbatim, no aggregator contacted"
    assert "X-Treg-Served-Via" not in r.headers
# --- the dashboard sees what the caller got -----------------------------------------------------

async def _exhausted(provider: str = "tikhub") -> None:
    from datetime import timedelta
    now = utcnow_naive()
    async with session_maker() as db:
        await ratestore.kv_put(db, STATE_NS, provider, LatestState(
            provider, 0.0, "USD", now, "exact", exhausted_until=now + timedelta(hours=1), health="exhausted").to_json(), ttl_s=3600)
        await db.commit()
    capacity_view.invalidate()


OK_ANSWER = (200, {"success": True, "data": VENDOR_BODY, "priceCents": 0.3})
CONTRACT_REFUSAL = (400, {"success": False, "error": "x",
                          "_orthogonal": {"error": "orthogonal_endpoint_contract", "message": "missing"}})


@pytest.mark.parametrize("skip_direct,vendor_body,answer,status,props", [
    # Skip-direct: the resolver knew the account was dry and went straight to the aggregator. The
    # caller got a 200; the dashboard used to see a 503 refused_by=capacity and nothing else.
    (True, None, OK_ANSWER, 200,
     {"outcome": "ok", "refused_by": None, "tier": "platform-overflow",
      "served_via": "overflow:orthogonal", "charged_micro": 3_000}),
    (True, None, (402, {"success": False, "error": "insufficient balance"}), 503,
     {"outcome": "treg_refused", "refused_by": "capacity"}),
    # The post-failure path: the vendor answered 402, the child served. One event, the child's,
    # and the strike is still on it.
    (False, b'{"detail":"Insufficient balance"}', OK_ANSWER, 200,
     {"outcome": "ok", "tier": "platform-overflow", "served_via": "overflow:orthogonal",
      "capacity_signal": "balance"}),
    # Not rescued: the caller gets treg's typed 503; the event keeps what the vendor answered.
    (False, b'{"detail":"nope"}', CONTRACT_REFUSAL, 503,
     {"status_code": 402, "outcome": "vendor_error", "tier": "platform", "capacity_signal": "balance"}),
], ids=["skip-direct-rescued", "skip-direct-not-rescued", "vendor-402-rescued", "vendor-402-not-rescued"])
async def test_an_overflow_attempt_is_one_event_saying_what_the_caller_got(
    clients: AsyncClient, overflow_on, monkeypatch, posthog_events,
    skip_direct, vendor_body, answer, status, props,
):
    await _route(price_micro=3_000)
    if skip_direct:
        await _exhausted()
    else:
        monkeypatch.setattr(call_service, "relay", _fake_relay(402, vendor_body))
    monkeypatch.setattr(O, "_send", _orthogonal([answer], []))
    r = await clients.get(f"/call/{EP}?aweme_id=7")
    assert r.status_code == status
    (e,) = await posthog_events()
    p = e["properties"]
    assert p["status_code"] == props.get("status_code", status)
    assert {k: p[k] for k in props} == props
    if "served_via" in props:
        assert r.headers["X-Treg-Served-Via"] == props["served_via"]
        result = call_service.catalog_results.classify(EP, r.status_code, r.content)
        assert (p["result_state"], p["result_reason"], p["hit"]) == (result.state, result.reason, result.hit)
        assert p["result_state"] != "error" and p["cache_admission"] != "error"
        assert not p.get("failure_kind") and not p.get("error")
    else:
        assert "served_via" not in p
        if not skip_direct:
            assert (p["result_state"], p["result_reason"]) == ("error", "http_error")
    if skip_direct and status == 200:
        assert p["call_ref"] == r.headers["X-Treg-Call-Id"]
        await audit.drain()
        rows = [x for x in (await clients.get("/calls")).json() if x["tool_name"] == EP]
        assert {x.get("credential_tier") for x in rows} == {"platform", "platform-overflow"}, "both DB rows stay"


async def test_served_overflow_replaces_a_direct_miss_with_the_child_hit(
        clients, overflow_on, monkeypatch, posthog_events):
    from treg.domain.catalog import results

    await _route()
    monkeypatch.setattr(call_service, "relay", _fake_relay(402, b'{"detail":"nope"}'))
    monkeypatch.setattr(O, "_send", _orthogonal([OK_ANSWER], []))
    monkeypatch.setattr(results, "has_result_rules", lambda endpoint_id: True)

    def classify(endpoint_id, status, body):
        if status == 200 and json.loads(body) == VENDOR_BODY:
            return results.Result("found", "adapter_hit")
        return results.Result("error", "provider_error", empty=True)

    monkeypatch.setattr(results, "classify", classify)
    r = await clients.get(f"/call/{EP}?aweme_id=7")
    assert r.status_code == 200 and r.json() == VENDOR_BODY
    event, = await posthog_events()
    p = event["properties"]
    assert (p["result_state"], p["result_reason"], p["hit"]) == ("found", "adapter_hit", True)
    assert p["cache_admission"] == "eligible" and p["refused_by"] is None and p["outcome"] == "ok"


# ---- the weekly verify: renewals are held to their own cap and the run to a budget -------------
# On 2026-09-07 the cron (`verify --all`, 2¢ cap) skipped every stamped route priced above 2¢ - 46
# routes mapped and verified on 2026-08-26 decayed off and no run could ever bring them back. A
# stamped route renews under `--renew-max-usd`; the 2¢ `--max-usd` is only for discovery.

def test_verify_plan_renews_stamped_routes_first_and_discovers_only_with_all():
    from datetime import timedelta
    from types import SimpleNamespace
    from treg import worker
    now = utcnow_naive()
    old = SimpleNamespace(endpoint_id="a.old", provider="a", enabled=True, last_verified_at=now - timedelta(days=6))
    fresh = SimpleNamespace(endpoint_id="a.fresh", provider="a", enabled=True, last_verified_at=now - timedelta(days=1))
    lapsed = SimpleNamespace(endpoint_id="b.lapsed", provider="b", enabled=False, last_verified_at=now - timedelta(days=9))
    never = SimpleNamespace(endpoint_id="b.never", provider="b", enabled=False, last_verified_at=None)
    plan = worker._verify_plan([fresh, never, old, lapsed], all_rows=True, only=None, max_usd=0.02, renew_max_usd=1.0)
    assert [(r.endpoint_id, cap) for r, cap in plan] == [
        ("b.lapsed", 1.0), ("a.old", 1.0), ("a.fresh", 1.0), ("b.never", 0.02)]
    without_all = worker._verify_plan([fresh, never, old, lapsed], all_rows=False, only=None, max_usd=0.02, renew_max_usd=1.0)
    assert [r.endpoint_id for r, _ in without_all] == ["b.lapsed", "a.old", "a.fresh"]
    only_b = worker._verify_plan([fresh, never, old, lapsed], all_rows=True, only={"b"}, max_usd=0.02, renew_max_usd=1.0)
    assert [r.endpoint_id for r, _ in only_b] == ["b.lapsed", "b.never"]


async def test_verify_run_visits_pricey_renewals_within_budget_and_skips_pricey_discovery(
    clients, overflow_on, monkeypatch,
):
    from datetime import timedelta
    from types import SimpleNamespace
    from treg import worker
    from treg.domain.capacity import verify as V
    from treg.domain.catalog import store as catalog_store
    monkeypatch.setattr(get_settings(), "secret_key", "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=")
    eps = [e for e in catalog_store.load().endpoints if e.get("test_request")][:3]
    assert len(eps) == 3
    now = utcnow_naive()
    specs = [  # (endpoint, price, enabled, stamped)
        (eps[0], 500_000, True, now - timedelta(days=6)),   # renewal, 50¢: above the 2¢ discovery cap
        (eps[1], 10_000, True, now - timedelta(days=1)),    # renewal, 1¢
        (eps[2], 500_000, False, None),                     # discovery, 50¢: held to the 2¢ cap
    ]
    async with session_maker() as db:
        for ep, price, enabled, stamped in specs:
            db.add(OverflowRoute(endpoint_id=ep["id"], aggregator="orthogonal", provider=ep["provider"],
                                 method=ep["method"], path=ep["path"], agg_slug=ep["provider"], agg_path=ep["path"],
                                 agg_price_micro=price, agg_unit="call", ratio=1.0, enabled=enabled,
                                 last_verified_at=stamped))
        await db.commit()
    from treg import oauth_providers
    monkeypatch.setattr(oauth_providers, "get", lambda *_: None)  # no direct key: spend = relay fee
    seen = []
    async def verify(client, route, **kwargs):
        seen.append(route.endpoint_id)
        return V.Verification(route.endpoint_id, route.aggregator, None, 200, True,
                              route.agg_price_micro, utcnow_naive())
    monkeypatch.setattr(V, "verify_route", verify)
    args = SimpleNamespace(all=True, only=None, max_usd=0.02, renew_max_usd=1.0, budget_usd=15.0)
    assert await worker._overflow_verify(args) == 0
    assert seen == [eps[0]["id"], eps[1]["id"]]   # oldest renewal first; the 50¢ discovery pair is skipped
    seen.clear()
    args.budget_usd = 0.30                          # the 50¢ renewal no longer fits; the 1¢ one still does
    assert await worker._overflow_verify(args) == 0
    assert seen == [eps[1]["id"]]


async def test_a_route_stored_before_a_rename_is_still_verified(clients, overflow_on, monkeypatch):
    from datetime import timedelta
    from types import SimpleNamespace
    from treg import oauth_providers, worker
    from treg.domain.capacity import verify as V
    from treg.domain.catalog import store as catalog_store
    ep = next(e for e in catalog_store.load().endpoints if e.get("test_request"))
    monkeypatch.setitem(catalog_store.load().id_aliases, "former.verify-me", ep["id"])
    stamped = utcnow_naive() - timedelta(days=6)
    async with session_maker() as db:
        db.add(OverflowRoute(endpoint_id="former.verify-me", aggregator="orthogonal", provider=ep["provider"],
                             method=ep["method"], path=ep["path"], agg_slug=ep["provider"], agg_path=ep["path"],
                             agg_price_micro=10_000, agg_unit="call", ratio=1.0, enabled=True,
                             last_verified_at=stamped))
        await db.commit()
    monkeypatch.setattr(oauth_providers, "get", lambda *_: None)

    async def verify(client, route, **kwargs):
        return V.Verification(route.endpoint_id, route.aggregator, None, 200, True,
                              route.agg_price_micro, utcnow_naive())
    monkeypatch.setattr(V, "verify_route", verify)
    args = SimpleNamespace(all=True, only=None, max_usd=0.02, renew_max_usd=1.0, budget_usd=15.0)
    assert await worker._overflow_verify(args) == 0
    async with session_maker() as db:
        assert (await db.get(OverflowRoute, ("former.verify-me", "orthogonal"))).last_verified_at > stamped


async def test_a_route_stored_before_a_rename_still_serves(clients: AsyncClient, overflow_on, monkeypatch):
    from treg.domain.catalog import results, store as catalog_store

    monkeypatch.setattr(results, "classify", lambda *_: results.Result("empty", "test_miss"))
    monkeypatch.setitem(catalog_store.load().id_aliases, "tikhub.former", EP)
    await _route(endpoint_id="tikhub.former")
    monkeypatch.setattr(call_service, "relay", _fake_relay(402, b'{"detail":"Insufficient balance"}'))
    envelope = {"success": True, "data": VENDOR_BODY, "priceCents": 0.3, "requestId": "run_1",
                "billing": {"chargedPriceCents": 0.3}}
    monkeypatch.setattr(O, "_send", _orthogonal([(200, envelope)], []))
    r = await clients.get(f"/call/{EP}?aweme_id=7&count=5")
    assert r.status_code == 200 and r.headers["X-Treg-Served-Via"] == "overflow:orthogonal", r.text


# ---- ContactOut ----

CONTACTOUT_EP = 'contactout.people.contact.work'
CONTACTOUT_PATH = '/v1/people/linkedin'
CONTACTOUT_QUERY = {'profile': 'https://linkedin.com/in/synthetic-test', 'email_type': 'work'}
CONTACTOUT_QUOTA = b'{"status_code":403,"message":"You\'re out of credits, please email your sales manager"}'
CONTACTOUT_BODY = {'status_code': 200, 'profile': {'work_email': ['test@example.test']}}

@pytest.fixture
def contactout_on(monkeypatch, overflow_on):
    monkeypatch.setenv('TREG_PLATFORM_PROVIDERS', 'contactout')
    monkeypatch.setenv('TREG_PLATFORM_KEY_CONTACTOUT', 'DIRECT-TEST')
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.mark.parametrize('budget,expected_calls', [(0.5,0),(1.0,1)])
async def test_contactout_renewal_budget_includes_direct_cost_and_uses_ephemeral_profile(monkeypatch,budget,expected_calls):
    import runpy
    from types import SimpleNamespace
    from treg.domain.capacity import verify as V
    namespace=runpy.run_path(str(Path(__file__).parents[1] / 'scripts' / 'contactout_overflow_verify.py'))
    main=namespace['main']
    globals_=main.__globals__
    candidate=next(dict(r) for r in R.load_seed() if r['endpoint_id']==CONTACTOUT_EP and r['aggregator']=='orthogonal')
    monkeypatch.setattr(R,'load_seed',lambda:[candidate])
    globals_['get_settings']=lambda:SimpleNamespace(platform_key_contactout='DIRECT-TEST',overflow_key_for=lambda p:'AGG-TEST')
    class Client:
        async def __aenter__(self):return self
        async def __aexit__(self,*args):pass
        async def post(self,*args,**kwargs):
            return httpx.Response(200,json={'profiles':{'one':{'li_vanity':'synthetic-renewal'}}})
    monkeypatch.setattr(httpx,'AsyncClient',lambda **kwargs:Client())
    seen=[]
    async def verify(client,route,**kwargs):
        seen.append(kwargs)
        assert kwargs['test_request']['queryParams']['profile'].endswith('/synthetic-renewal')
        assert kwargs['test_request']['queryParams']['include_phone']=='true'
        return V.Verification(CONTACTOUT_EP,'orthogonal',200,200,True,550000,utcnow_naive())
    monkeypatch.setattr(V,'verify_route',verify)
    result=await main(SimpleNamespace(budget_usd=budget,apply=False))
    assert len(seen)==expected_calls
    assert result==(0 if expected_calls else 1)


# ---- an aggregator's OWN per-request 4xx is request-scoped, never a strike --------------------
# 2026-09-08: one Orthogonal 400 (its request validation, no vendor data) parsed as `malformed`,
# which is AGGREGATOR_SIDE - overflow:orthogonal was struck for 15 minutes for every org, and every
# Apollo call for that quarter hour became provider_capacity_unavailable with no route left.

APOLLO_SEARCH_EP = "apollo.people.search"       # POST /mixed_people/api_search, catalog cost FREE
APOLLO_SEARCH_PATH = "/mixed_people/api_search"
ORTHOGONAL_OWN_400 = {"success": False, "error": "query.page must be a string"}
ORTHOGONAL_OWN_422 = {"success": False, "error": "Unprocessable: body.per_page exceeds 100",
                      "_orthogonal": {"message": "body.per_page exceeds 100"}}


def test_orthogonal_parse_reserves_malformed_for_what_is_not_an_envelope():
    from treg.infra.upstream.aggregators import AGGREGATOR_SIDE, orthogonal
    own_400 = orthogonal.parse(400, json.dumps(ORTHOGONAL_OWN_400).encode())
    own_422 = orthogonal.parse(422, json.dumps(ORTHOGONAL_OWN_422).encode())
    own_404 = orthogonal.parse(404, b'{"success":false,"error":"Unknown api slug"}')
    for res in (own_400, own_422, own_404):
        assert res.failure == "contract" and res.failure not in AGGREGATOR_SIDE
        assert res.cost_micro == 0 and res.upstream_status is None and res.upstream_body == b""
    assert own_422.detail == "body.per_page exceeds 100", "the aggregator's own message, for the caller"
    # what still blames the aggregator as a whole
    assert orthogonal.parse(402, b'{"success":false,"error":"insufficient balance"}').failure == "aggregator_balance"
    assert orthogonal.parse(401, b'{"error":"invalid key"}').failure == "aggregator_auth"
    assert orthogonal.parse(500, b'{"success":false,"error":"internal"}').failure == "malformed"
    assert orthogonal.parse(502, b"<html>bad gateway</html>").failure == "malformed"
    assert orthogonal.parse(200, b"<html>").failure == "malformed"
    # a 4xx that DOES carry the vendor's body is the vendor's answer, relayed as before
    relayed = orthogonal.parse(422, json.dumps({"success": False, "error": "API request failed with status 422",
                                                "data": {"error": "Please provide at least one of: first_name"}}).encode())
    assert relayed.failure is None and relayed.upstream_status == 422


def test_orthogonal_build_preserves_repeated_query_keys_as_arrays():
    """Repeated query-string params like `organization_naics_codes[]=22&organization_naics_codes[]=62`
    must be preserved as arrays, not collapsed to a single value (issue #1392)."""
    from types import SimpleNamespace
    from treg.infra.upstream.aggregators import orthogonal
    route = SimpleNamespace(agg_slug="apollo", agg_path="/mixed_companies/search")
    query = [
        ("organization_naics_codes[]", "22"),
        ("organization_naics_codes[]", "62"),
        ("per_page", "10"),
    ]
    req = orthogonal.build(route, "KEY", query, None)
    assert req.json["query"] == {
        "organization_naics_codes[]": ["22", "62"],
        "per_page": "10",
    }, "repeated keys should become arrays; single keys stay strings"
    # Also verify single-value is a string, not a list
    single_query = [("q", "search term")]
    req2 = orthogonal.build(route, "KEY", single_query, None)
    assert req2.json["query"]["q"] == "search term"
    # And verify numbers are stringified
    number_query = [("limit", 5)]
    req3 = orthogonal.build(route, "KEY", number_query, None)
    assert req3.json["query"]["limit"] == "5"


async def _orthogonal_lock():
    async with session_maker() as db:
        raw = await ratestore.kv_get(db, LOCK_NS, "overflow:orthogonal")
    return Lock.from_json(raw) if raw else None


async def test_orthogonals_own_400_is_request_scoped_and_never_strikes_the_aggregator(
    clients: AsyncClient, overflow_on, monkeypatch,
):
    """The old wrong outcome: the vendor 402 became a typed 503, overflow:orthogonal went unhealthy
    for 15 minutes for every org. Now: the caller gets the refusal for treg's own account, nothing charged, no mark, and
    the very next call reaches Orthogonal again."""
    await _route(price_micro=3_000)
    monkeypatch.setattr(call_service, "relay", _fake_relay(402, b'{"detail":"nope"}'))
    seen = []
    monkeypatch.setattr(O, "_send", _orthogonal([(400, ORTHOGONAL_OWN_400),
                                                 (200, {"success": True, "data": VENDOR_BODY, "priceCents": 0.3})], seen))
    before = await _balance(clients)
    r = await clients.get(f"/call/{EP}?aweme_id=7")
    assert r.status_code == 503 and r.json()["detail"]["error"] == "provider_capacity_unavailable" and "nope" not in r.text, "treg's refusal, not the relay's envelope"
    assert "X-Treg-Served-Via" not in r.headers
    assert await _balance(clients) == before and await _holds() == []
    lock = await _orthogonal_lock()
    assert lock is None or not lock.is_active(), "a request-scoped refusal is not an aggregator outage"
    r2 = await clients.get(f"/call/{EP}?aweme_id=7")
    assert r2.status_code == 200 and r2.headers["X-Treg-Served-Via"] == "overflow:orthogonal", r2.text
    assert len(seen) == 2 and before - await _balance(clients) == 3_000
    await audit.drain()
    from treg.models import CallRecord
    async with session_maker() as db:
        children = (await db.execute(select(CallRecord).where(CallRecord.credential_tier == "platform-overflow"))).scalars().all()
    refused = [c for c in children if (c.error_response or "").endswith("contract")]
    assert len(children) == 2 and len(refused) == 1, "both child attempts are on the record"
    assert refused[0].cost_charged_micro == 0 and refused[0].cost_observed_micro == 0


async def test_orthogonals_own_422_on_the_skip_direct_ladder_is_a_typed_503_naming_the_refusal(
    clients: AsyncClient, overflow_on, monkeypatch,
):
    """No vendor answer exists on this ladder, so the caller gets treg's typed 503 that says the
    relay refused THIS request - never Orthogonal's envelope as if Apollo had answered - and the
    aggregator stays healthy for the next caller."""
    await _route(endpoint_id=APOLLO_SEARCH_EP, provider="apollo", method="POST", path=APOLLO_SEARCH_PATH,
                 price_micro=2_000, ratio=None)
    # The search is free, so only its own quota can hold it (a balance mark never refuses it).
    await capacity_marks.strike("apollo", endpoint_id=APOLLO_SEARCH_EP, kind="quota",
                                resets_at=utcnow_naive() + timedelta(hours=1), immediate=True)
    capacity_view.invalidate()

    async def never(*a, **k):
        raise AssertionError("the direct relay must not run")
    monkeypatch.setattr(call_service, "relay", never)
    seen = []
    monkeypatch.setattr(O, "_send", _orthogonal([(422, ORTHOGONAL_OWN_422)], seen))
    before = await _balance(clients)
    r = await clients.post(f"/call/{APOLLO_SEARCH_EP}", json={"person_titles": ["cto"], "per_page": 500})
    assert r.status_code == 503 and r.headers["X-Treg-Error"] == "1", r.text
    detail = r.json()["detail"]
    assert detail["error"] == "provider_capacity_unavailable" and detail["provider"] == "apollo"
    assert "contract" in detail["message"] and "body.per_page exceeds 100" in detail["message"]
    assert "nothing was charged" in detail["message"]
    assert "success" not in r.json() and r.headers.get("X-Treg-Cost-Micro") in (None, "0")
    assert await _balance(clients) == before and await _holds() == []
    lock = await _orthogonal_lock()
    assert lock is None or not lock.is_active(), "one refused request must not take the relay offline"
    assert len(seen) == 1


# ---- the catalog discloses what a relayed call bills -------------------------------------------

async def test_catalog_get_discloses_the_overflow_price_of_a_free_endpoint(clients: AsyncClient, overflow_on):
    """apollo.people.search is catalog-free and billed $0.002 through Orthogonal 8,810 times on
    2026-09-08; nothing on the read surface said a free endpoint could bill. The route's price now
    rides on the endpoint row whenever the deployment can relay it."""
    await _route(endpoint_id=APOLLO_SEARCH_EP, provider="apollo", method="POST", path=APOLLO_SEARCH_PATH,
                 price_micro=2_000, ratio=None)
    r = await clients.get(f"/catalog/endpoints/{APOLLO_SEARCH_EP}")
    assert r.status_code == 200, r.text
    ep = r.json()["endpoint"]
    assert ep["cost"]["usd"] == 0 and ep["platform_eligible"] is True
    assert ep["overflow_price_usd"] == 0.002 and ep["overflow_via"] == "orthogonal"
    assert ep["overflow_price_unit"] == "call"
    assert any("overflow relay (orthogonal)" in h and "$0.002 per call" in h for h in r.json()["hints"])


async def test_catalog_get_says_nothing_about_overflow_when_the_deployment_cannot_relay(
    clients: AsyncClient, overflow_on, monkeypatch,
):
    await _route(endpoint_id=APOLLO_SEARCH_EP, provider="apollo", method="POST", path=APOLLO_SEARCH_PATH,
                 price_micro=2_000, ratio=None)
    # a disabled route is no route
    await _route(endpoint_id=EP, price_micro=3_000, enabled=False)
    r = await clients.get(f"/catalog/endpoints/{EP}")
    assert "overflow_price_usd" not in r.json()["endpoint"]
    # mode off: the price is not a price this deployment can bill
    monkeypatch.setenv("TREG_OVERFLOW_MODE", "off")
    get_settings.cache_clear()
    r = await clients.get(f"/catalog/endpoints/{APOLLO_SEARCH_EP}")
    assert "overflow_price_usd" not in r.json()["endpoint"]
    assert not any("overflow relay" in h for h in r.json()["hints"])


@pytest.mark.parametrize('skip_direct', [False, True])
@pytest.mark.parametrize('cap,status', [('0.0015', 402), ('0.003', 200)])
async def test_caller_ceiling_checks_actual_overflow_reserve(
    clients, overflow_on, monkeypatch, skip_direct, cap, status,
):
    await _route(price_micro=3000)
    if skip_direct:
        await _exhausted()
    monkeypatch.setattr(call_service, 'relay', _fake_relay(402, b'{"detail":"Insufficient balance"}'))
    seen = []
    envelope = {'success': True, 'data': VENDOR_BODY, 'priceCents': 0.3,
                'billing': {'chargedPriceCents': 0.3}}
    monkeypatch.setattr(O, '_send', _orthogonal([(200, envelope)], seen))
    before = await _balance(clients)
    response = await clients.get(f'/call/{EP}?aweme_id=7',
                                headers={'X-Treg-Route-Max-Cost': cap})
    assert response.status_code == status, response.text
    assert before - await _balance(clients) == (3000 if status == 200 else 0)
    assert len(seen) == (1 if status == 200 else 0)
    assert await _holds() == []
    if status == 402:
        assert response.json()['detail']['error'] == 'route_max_cost'
        assert await _rows(OverflowSpend) == [], "a doomed child never touches the shared budget row"


@pytest.mark.parametrize('skip_direct', [False, True])
async def test_a_spent_budget_is_still_the_answer_under_a_low_ceiling(
    clients, overflow_on, monkeypatch, skip_direct,
):
    # Raising the ceiling could not serve the call: the capacity refusal stands.
    await _route(price_micro=3000)
    if skip_direct:
        await _exhausted()
    async with session_maker() as db:
        await add_in_transaction(db, 'orthogonal', get_settings().overflow_daily_budget_micro, 0)
        await db.commit()
    monkeypatch.setattr(call_service, 'relay', _fake_relay(402, b'{"detail":"Insufficient balance"}'))
    seen = []
    monkeypatch.setattr(O, '_send', _orthogonal([(200, {})], seen))
    response = await clients.get(f'/call/{EP}?aweme_id=7', headers={'X-Treg-Route-Max-Cost': '0.0015'})
    assert response.status_code == 503, response.text
    assert response.json()['detail']['error'] == 'provider_capacity_unavailable'
    assert seen == [] and await _holds() == []


# --- Icypeas: "out of credits" is a 200 (2026-09-27) ------------------------------------------

@pytest.fixture
def icypeas_on(monkeypatch):
    monkeypatch.setenv("TREG_PLATFORM_KEY_ICYPEAS", "PLATFORM-ICYPEAS")
    monkeypatch.setenv("TREG_PLATFORM_PROVIDERS", "icypeas")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


async def test_icypeas_out_of_credits_200_is_never_billed_and_strikes_the_breaker(
        clients: AsyncClient, icypeas_on, monkeypatch):
    """A 200 that says treg's pool is empty is not a served answer: the hold is released, the
    breaker counts a strike."""
    monkeypatch.setattr(call_service, "relay", _fake_relay(200, ICYPEAS_OUT_OF_CREDITS))
    before = await _balance(clients)
    r = await clients.post("/call/icypeas.people.search",
                           json={"query": {"currentJobTitle": {"include": ["CEO"]}}, "pagination": {"size": 50}})
    assert r.status_code == 503 and r.json()["detail"]["error"] == "provider_capacity_unavailable", "treg's refusal, never a 200 with the vendor's error inside"
    assert await _balance(clients) == before and await _holds() == []
    entries = [e for e in await _rows(LedgerEntry) if e.kind != "grant"]
    assert sorted(e.kind for e in entries) == ["release", "reserve"]
    assert next(e for e in entries if e.kind == "release").meta.get("reason") == "capacity_balance"
    async with session_maker() as db:
        lock = Lock.from_json(await ratestore.kv_get(db, LOCK_NS, "icypeas"))
    assert lock.strikes == 1


async def test_dataforseo_cost_limit_200_is_never_billed_and_strikes_the_breaker(
        clients: AsyncClient, monkeypatch):
    """DataForSEO's spent account cost limit is HTTP 200 with its own `status_code` 40203, on the
    envelope or on the task. Treg's account, not the caller's: released, and a strike on the breaker."""
    from treg.domain.capacity import signatures as S
    msg = "The money limit per day has been exceeded: 1000.0984 >= 1000."
    task = {"version": "0.1", "status_code": 20000, "tasks": [{"status_code": 40203, "status_message": msg}]}
    assert S.is_exhausting(S.classify("dataforseo", 200, None, json.dumps(task).encode()))
    assert S.classify("dataforseo", 200, None, b'{"status_code": 40202}') is None, "a per-minute rate limit"
    assert S.classify("dataforseo", 200, None, b'{"tasks": [{"status_code": 40501}]}') is None, "a caller's error"
    monkeypatch.setenv("TREG_PLATFORM_KEY_DATAFORSEO", "login:password")
    monkeypatch.setenv("TREG_PLATFORM_PROVIDERS", "dataforseo")
    get_settings.cache_clear()
    out = json.dumps({"version": "0.1", "status_code": 40203, "status_message": msg, "cost": 0,
                      "tasks_count": 0, "tasks_error": 0, "tasks": None}).encode()
    monkeypatch.setattr(call_service, "relay", _fake_relay(200, out))
    before = await _balance(clients)
    r = await clients.post("/call/dataforseo.google.serp.organic",
                           json=[{"keyword": "coffee", "location_code": 2840, "language_code": "en"}])
    assert r.status_code == 503 and r.json()["detail"]["error"] == "provider_capacity_unavailable", r.text
    assert "40203" not in r.text and "money limit" not in r.text
    assert await _balance(clients) == before and await _holds() == []
    release = next(e for e in await _rows(LedgerEntry) if e.kind == "release")
    assert release.meta.get("reason") == "capacity_balance"
    async with session_maker() as db:
        lock = Lock.from_json(await ratestore.kv_get(db, LOCK_NS, "dataforseo"))
    assert lock.strikes == 1
    get_settings.cache_clear()


async def test_serpstat_limits_exceeded_200_is_never_billed_and_strikes_the_breaker(
        clients: AsyncClient, monkeypatch):
    """Serpstat's exhausted credit pool is HTTP 200 with JSON-RPC error 32012. Treg's account,
    not the caller's: released, and a strike on the breaker. The caller gets the typed 503,
    never the 200 envelope."""
    from treg.domain.capacity import signatures as S
    out = b'{"id":"1","error":{"code":32012,"message":"Limits exceeded","data":null}}'
    assert S.is_exhausting(S.classify("serpstat", 200, None, out))
    monkeypatch.setenv("TREG_PLATFORM_KEY_SERPSTAT", "PLATFORM-SERPSTAT")
    monkeypatch.setenv("TREG_PLATFORM_PROVIDERS", "serpstat")
    get_settings.cache_clear()
    monkeypatch.setattr(call_service, "relay", _fake_relay(200, out))
    before = await _balance(clients)
    r = await clients.post(
        "/call/serpstat.google.keywords.volume",
        json={"method": "SerpstatKeywordProcedure.getKeywordsInfo", "id": "1",
              "params": {"keywords": ["seo"], "se": "g_us"}})
    assert r.status_code == 503 and r.json()["detail"]["error"] == "provider_capacity_unavailable", r.text
    assert "32012" not in r.text and "Limits exceeded" not in r.text
    assert await _balance(clients) == before and await _holds() == []
    release = next(e for e in await _rows(LedgerEntry) if e.kind == "release")
    assert release.meta.get("reason") == "capacity_balance"
    async with session_maker() as db:
        lock = Lock.from_json(await ratestore.kv_get(db, LOCK_NS, "serpstat"))
    assert lock.strikes == 1
    get_settings.cache_clear()


async def test_icypeas_out_of_credits_200_overflows_through_orthogonal(
        clients: AsyncClient, overflow_on, monkeypatch):
    monkeypatch.setenv("TREG_PLATFORM_KEY_ICYPEAS", "PLATFORM-ICYPEAS")
    monkeypatch.setenv("TREG_PLATFORM_PROVIDERS", "icypeas")
    get_settings.cache_clear()
    await _route(endpoint_id="icypeas.people.enrich", provider="icypeas", path="/scrape/profile",
                 price_micro=20_000, ratio=0.7)
    monkeypatch.setattr(call_service, "relay", _fake_relay(200, ICYPEAS_OUT_OF_CREDITS))
    profile = {"success": True, "result": {"firstname": "hashed"}}
    envelope = {"success": True, "data": profile, "priceCents": 2.0, "requestId": "run_i",
                "billing": {"chargedPriceCents": 2.0}}
    seen = []
    monkeypatch.setattr(O, "_send", _orthogonal([(200, envelope)], seen))
    before = await _balance(clients)
    r = await clients.get("/call/icypeas.people.enrich?url=https://www.linkedin.com/in/x")
    assert r.status_code == 200 and r.json() == profile, r.text
    assert r.headers["X-Treg-Served-Via"] == "overflow:orthogonal"
    assert before - await _balance(clients) == 20_000, "the aggregator's price once; the empty-pool 200 was released"
    assert len(seen) == 1 and seen[0].json["api"] == "icypeas" and seen[0].json["path"] == "/scrape/profile"


async def _sync_icypeas_seed():
    """The seed as the weekly verify leaves it: every route freshly verified."""
    from treg.domain.catalog import store as catalog_store
    now = utcnow_naive()
    seed = [{**r, "verified_at": now.isoformat()} for r in R.load_seed() if r["provider"] == "icypeas"]
    async with session_maker() as db:
        await R.apply_sync(db, seed, catalog=catalog_store.load(), now=now)
        await db.commit()
    routes_view.invalidate()
    capacity_view.invalidate()


async def test_icypeas_people_search_overflows_at_orthogonals_flat_fee(clients: AsyncClient, overflow_on, monkeypatch):
    """We pay per row, Orthogonal a flat cent per request (charged 1 cent for 200 leads live):
    the fixed-fee exception admits the route, and an empty-pool 200 is served through it."""
    monkeypatch.setenv("TREG_PLATFORM_KEY_ICYPEAS", "PLATFORM-ICYPEAS")
    monkeypatch.setenv("TREG_PLATFORM_PROVIDERS", "icypeas")
    get_settings.cache_clear()
    await _sync_icypeas_seed()
    rows = {r.endpoint_id: r for r in await _rows(OverflowRoute)}
    assert rows["icypeas.people.search"].enabled, rows["icypeas.people.search"].disabled_reason
    assert not rows["icypeas.people.email.find"].enabled, "the exception names one verified contract, nothing else"
    monkeypatch.setattr(call_service, "relay", _fake_relay(200, ICYPEAS_OUT_OF_CREDITS))
    page = {"total": 3411, "success": True, "leads": [{"firstname": "hashed"}] * 50}
    envelope = {"success": True, "data": page, "priceCents": 1, "requestId": "run_p",
                "billing": {"chargedPriceCents": 1}}
    seen = []
    monkeypatch.setattr(O, "_send", _orthogonal([(200, envelope)], seen))
    before = await _balance(clients)
    body = {"query": {"currentJobTitle": {"include": ["Engineer"]}}, "pagination": {"size": 50}}
    r = await clients.post("/call/icypeas.people.search", json=body)
    assert r.status_code == 200 and r.json() == page, r.text
    assert r.headers["X-Treg-Served-Via"] == "overflow:orthogonal"
    assert before - await _balance(clients) == 10_000
    assert seen[0].json == {"api": "icypeas", "path": "/api/find-people", "body": body}
    assert await _holds() == []


async def test_an_overflow_only_spend_refusal_gives_back_the_call_slot(clients: AsyncClient, overflow_on, monkeypatch):
    await _route(price_micro=3_000)
    await _exhausted()
    org_id = (await clients.get("/auth/me")).json()["org_id"]
    r = await clients.post(f"/orgs/{org_id}/agents",
                           json={"name": "rep-overflow", "daily_call_cap": 1, "daily_spend_cap_micro": 0})
    assert r.status_code == 200, r.text
    agent = r.json()
    seen = []
    monkeypatch.setattr(O, "_send", _orthogonal([(200, {"success": True, "data": VENDOR_BODY, "priceCents": 0.3})], seen))
    for n in (1, 2, 3):
        r = await clients.get(f"/call/{EP}?aweme_id={n}", headers={"X-Treg-Token": agent["token"]})
        assert r.status_code == 429 and r.json()["detail"]["error"] == "member_spend_cap_reached", r.text
    assert seen == []
    await clients.patch(f"/orgs/{org_id}/members/{agent['user_id']}/spend-cap",
                        json={"daily_spend_cap_micro": -1})
    r = await clients.get(f"/call/{EP}?aweme_id=4", headers={"X-Treg-Token": agent["token"]})
    assert r.status_code == 200 and r.headers["X-Treg-Served-Via"] == "overflow:orthogonal", r.text


async def test_an_overflow_reserve_refused_by_the_money_queue_is_the_one_event(
    clients: AsyncClient, overflow_on, monkeypatch, posthog_events,
):
    from test_routing import _money_queue_busy_after

    await _route(price_micro=3_000)
    monkeypatch.setattr(call_service, "relay", _fake_relay(402, b'{"detail":"Insufficient balance"}'))
    seen = []
    monkeypatch.setattr(O, "_send", _orthogonal([(200, {})], seen))
    _money_queue_busy_after(monkeypatch, 1)  # the direct reserve is admitted, the child's is not
    before = await _balance(clients)
    r = await clients.get(f"/call/{EP}?aweme_id=7")
    assert r.status_code == 429, r.text
    assert r.json()["detail"]["error"] == "money_admission_timeout"
    assert seen == [] and await _balance(clients) == before and await _holds() == []
    (e,) = await posthog_events()
    p = e["properties"]
    assert (p["status_code"], p["refused_by"], p["outcome"], p["failure_kind"]) == (
        429, "cap", "treg_refused", "money_admission_timeout")
    assert p["tier"] == "platform" and p["capacity_signal"] == "balance"
    await audit.drain()
    [row] = [x for x in (await clients.get("/calls")).json() if x["tool_name"] == EP]
    assert row["status_code"] == 402, "the direct attempt's row keeps what the vendor answered"
