"""A sponsored call of a routed endpoint (`treg.<job>:free`): it routes among the children a pool
opens and the team's pins leave it, each child a sponsored call of its own, admitted, counted and
finished on its own, on treg's key, with nothing charged or recorded."""
from __future__ import annotations

import json
import logging

import pytest

from treg import policy
from treg.application.call import service as call_service
from treg.config import get_settings
from treg.domain.catalog import store as catalog_store
from treg.infra.db import session_maker
from treg.models import CapabilityPin

from test_call_events import _flushed, events_on  # noqa: F401
from test_marketplace_call import _balance, platform_on  # noqa: F401
from test_route_verify import _bb, _relay, verifiers_on  # noqa: F401
from test_routing import _relay_by_provider
from test_sponsored_call import (SPONSORED_ID, _nothing_recorded, _org_id, forwarding, free,  # noqa: F401
                                 sponsor)
from test_sponsored_forward import _mcp_call, _no_call_record, sponsored_service  # noqa: F401

VERIFY = "treg.people.email.verify"
TOMBA, HUNTER = "tomba.people.email.verify", "hunter.people.email.verify"
ADDRESS = {"email": "patrick@stripe.com"}


def _word(status: str | None) -> tuple[int, dict]:
    return 200, {"data": {"email": {"status": status, "score": 50}, "status": status, "score": 50}}


async def _parent_meta(events, response):
    sent = await _flushed(events)
    [parent] = [e for e in sent if e["call_ref"] == response.headers["X-Treg-Call-Id"]]
    for child in sent:
        if child is not parent:
            assert not {"free_stop", "free_limit_scope"}.intersection(child["input_meta"] or {})
    return parent["input_meta"]


@pytest.mark.parametrize("sponsor", [[TOMBA]], indirect=True)
async def test_it_routes_only_among_the_sponsored_children_and_costs_nothing(
        clients, free, verifiers_on, sponsor, monkeypatch):
    seen = []
    monkeypatch.setattr(call_service, "relay", _relay({"tomba-verify": [_word("valid")]}, seen))
    before = await _balance(clients)
    r = await free.post(f"/call/{VERIFY}", json=ADDRESS)
    assert r.status_code == 200, r.text
    assert seen == ["tomba-verify"], "bounceban is cheaper but no pool opens it"
    assert r.json()["output"]["valid"] is True and r.json()["_treg"]["provider"] == "tomba"
    assert r.headers["X-Treg-Cost-Micro"] == "0" and SPONSORED_ID.match(r.headers["X-Treg-Call-Id"])
    assert await _balance(clients) == before
    [ctx] = sponsor["asked"]
    assert (ctx.endpoint_id, ctx.funding) == (TOMBA, "sponsored")
    assert [o for _, _, o in sponsor["finished"]] == [policy.SponsorOutcome.SERVED]
    await _nothing_recorded(await _org_id(clients))


@pytest.mark.parametrize("sponsor", [[TOMBA]], indirect=True)
async def test_parameter_warnings_share_the_sponsored_parent_call_id(
        free, verifiers_on, sponsor, monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger="treg.param_check")
    monkeypatch.setattr(get_settings(), "param_check", "log")
    cat = catalog_store.load()
    monkeypatch.setitem(cat.contracts["people.email.verify"].identity_specs, "email",
                        {"type": "string", "maxLength": 5})
    monkeypatch.setitem(cat.by_id[TOMBA]["input"]["queryParams"]["email"], "maxLength", 5)
    monkeypatch.setattr(call_service, "relay", _relay({"tomba-verify": [_word("valid")]}, []))
    r = await free.post(f"/call/{VERIFY}", json=ADDRESS)
    assert r.status_code == 200, r.text
    call_ref = r.headers["X-Treg-Call-Id"]
    assert SPONSORED_ID.match(call_ref)
    assert [json.loads(record.getMessage().split(" ", 1)[1]) for record in caplog.records
            if record.name == "treg.param_check"] == [
        {"endpoint_id": VERIFY, "parameter": "body.email", "rule": "length",
         "tier": "routed", "road": "routed", "call_ref": call_ref},
        {"endpoint_id": TOMBA, "parameter": "queryParams.email", "rule": "length",
         "tier": "platform", "road": "routed_plan", "call_ref": call_ref},
    ]


@pytest.mark.parametrize("sponsor", [[TOMBA, HUNTER]], indirect=True)
async def test_a_miss_goes_on_to_the_next_sponsored_child_and_each_counts(
        clients, free, verifiers_on, sponsor, monkeypatch):
    seen = []
    monkeypatch.setattr(call_service, "relay", _relay(
        {"tomba-verify": [_word(None)], "hunter-verify": [_word("valid")]}, seen))
    r = await free.post(f"/call/{VERIFY}", json=ADDRESS)
    assert r.status_code == 200, r.text
    assert seen == ["tomba-verify", "hunter-verify"]
    assert [ctx.endpoint_id for ctx in sponsor["asked"]] == [TOMBA, HUNTER]
    assert len(sponsor["finished"]) == 2
    assert r.headers["X-Treg-Cost-Micro"] == "0"
    await _nothing_recorded(await _org_id(clients))


# Tomba's verification holds $0.0089 and Hunter's $0.01225 here, asked in that order.
@pytest.mark.parametrize("sponsor", [{"endpoints": [TOMBA, HUNTER], "call_max_micro": 10_000}], indirect=True)
async def test_it_stops_at_the_first_child_dearer_than_a_free_call_and_offers_the_paid_rest(
        clients, free, verifiers_on, sponsor, monkeypatch, events_on):
    seen = []
    monkeypatch.setattr(call_service, "relay", _relay(
        {"tomba-verify": [_word(None)], "hunter-verify": [_word("valid")]}, seen))
    r = await free.post(f"/call/{VERIFY}", json=ADDRESS)
    assert r.status_code == 200, r.text
    assert seen == ["tomba-verify"], "Hunter is dearer than a free call covers: the walk stops there"
    meta = r.json()["_treg"]
    assert meta["outcome"] == "miss" and r.headers["X-Treg-Route-Stopped"] == "free_call_max"
    assert (await _parent_meta(events_on, r))["free_stop"] == "free_call_max"
    assert meta["stopped_before"] == {"provider": "hunter", "estimated_cost_usd": 0.01225, "free_call_max_usd": 0.01}
    assert meta["paid_retry"] == {"endpoint_id": VERIFY, "headers": {"X-Treg-Route-Exclude": "tomba"}}
    assert meta["message"] == ("No free provider had an answer. The next one costs about $0.01225; a free call "
                               f"covers up to $0.01. Paid call: `{VERIFY}` without `:free`, with the headers in "
                               "`paid_retry` to skip providers already asked.")
    assert [ctx.endpoint_id for ctx in sponsor["asked"]] == [TOMBA]
    assert len(sponsor["finished"]) == 1
    assert r.headers["X-Treg-Cost-Micro"] == "0"
    await _nothing_recorded(await _org_id(clients))


@pytest.mark.parametrize("sponsor", [{"endpoints": [TOMBA, HUNTER], "call_max_micro": 5_000}], indirect=True)
async def test_a_first_child_dearer_than_a_free_call_answers_the_paid_route(
        clients, free, verifiers_on, sponsor, monkeypatch, events_on):
    seen = []
    monkeypatch.setattr(call_service, "relay", _relay({}, seen))
    r = await free.post(f"/call/{VERIFY}", json=ADDRESS)
    assert r.status_code == 400, r.text
    detail = r.json()["detail"]
    assert r.headers["X-Treg-Error-Code"] == detail["error"] == "sponsored_over_cap"
    assert detail["stopped_before"]["provider"] == "tomba"
    assert detail["paid_retry"] == {"endpoint_id": VERIFY}
    assert (await _parent_meta(events_on, r))["free_stop"] == "sponsored_over_cap"
    assert detail["message"] == ("This request can cost $0.0089; a free call covers up to $0.005. "
                                 f"Paid call: `{VERIFY}` without `:free`.")
    assert seen == [] and sponsor["asked"] == [] and sponsor["finished"] == []
    await _nothing_recorded(await _org_id(clients))


@pytest.mark.parametrize("sponsor", [{"endpoints": [TOMBA, HUNTER], "call_max_micro": 10_000}], indirect=True)
async def test_a_cheaper_child_after_the_dearer_one_is_not_asked(clients, free, verifiers_on, sponsor, monkeypatch):
    seen = []
    monkeypatch.setattr(call_service, "relay", _relay({"tomba-verify": [_word("valid")]}, seen))
    r = await free.post(f"/call/{VERIFY}", json=ADDRESS, headers={"X-Treg-Route-Prefer": "hunter"})
    assert r.status_code == 400, r.text
    assert r.json()["detail"]["stopped_before"]["provider"] == "hunter"
    assert seen == [] and sponsor["asked"] == []


@pytest.mark.parametrize("sponsor", [{"endpoints": [TOMBA, HUNTER], "call_max_micro": 10_000}], indirect=True)
@pytest.mark.parametrize("status", [500, 422])
async def test_a_later_cap_preserves_the_provider_error(free, verifiers_on, sponsor, monkeypatch, status):
    # After a 422 the next provider must be free on failure to reach the cap check.
    monkeypatch.setitem(catalog_store.load().by_id[HUNTER]["cost"], "type", "per_success")
    monkeypatch.setattr(call_service, "relay", _relay({"tomba-verify": [(status, {"error": "failed"})]}, []))
    r = await free.post(f"/call/{VERIFY}", json=ADDRESS, headers={"X-Treg-Route-Prefer": "tomba"})
    assert r.status_code == 502, r.text
    detail = r.json()["detail"]
    assert detail["error"] == "route_failed" and "paid_retry" not in detail
    assert [(t["outcome"], t["status"]) for t in detail["tried"]] == [("error", status), ("skipped", 400)]


@pytest.mark.parametrize("sponsor", [[TOMBA, HUNTER]], indirect=True)
@pytest.mark.parametrize(("status", "scope", "attempts"), [
    (429, None, 2), (429, "concurrency", 2), (429, "endpoint", 2), (429, "team", 1), (503, "team", 2),
])
async def test_with_no_sponsored_call_left_it_answers_the_refusal(
        clients, free, verifiers_on, sponsor, monkeypatch, events_on, status, scope, attempts):
    seen = []
    monkeypatch.setattr(call_service, "relay", _relay({}, seen))
    sponsor["answer"] = policy.SponsorRefusal(status, "Try later.", 600, scope=scope)
    r = await free.post(f"/call/{VERIFY}", json=ADDRESS)
    assert r.status_code == status, r.text
    kind = "sponsored_unavailable" if status == 503 else "sponsored_refused"
    assert r.headers["X-Treg-Error-Code"] == kind and r.headers["Retry-After"] == "600"
    detail = r.json()["detail"]
    assert detail["endpoint_id"] == VERIFY
    assert len(sponsor["asked"]) == attempts
    if status == 429 and scope in ("endpoint", "team"):
        assert detail["paid_retry"] == {"endpoint_id": VERIFY}
    else:
        assert "paid_retry" not in detail
    meta = await _parent_meta(events_on, r)
    assert meta["free_stop"] == kind
    assert meta.get("free_limit_scope") == detail.get("limit_scope") == (scope if status == 429 else None)
    assert seen == [] and sponsor["finished"] == []
    await _nothing_recorded(await _org_id(clients))


@pytest.mark.parametrize("sponsor", [[TOMBA, HUNTER]], indirect=True)
@pytest.mark.parametrize(("first", "second", "chosen"), [
    ("concurrency", "endpoint", "endpoint"), ("endpoint", "team", "team"),
    ("endpoint", "concurrency", "endpoint"), ("concurrency", None, "concurrency"),
])
async def test_route_prefers_team_then_endpoint_then_first_refusal(
        free, verifiers_on, sponsor, first, second, chosen):
    sponsor["answer"] = [policy.SponsorRefusal(429, "First.", 10, scope=first),
                         policy.SponsorRefusal(429, "Second.", 20, scope=second)]
    r = await free.post(f"/call/{VERIFY}", json=ADDRESS)
    assert r.status_code == 429, r.text
    assert r.json()["detail"]["limit_scope"] == chosen
    assert r.headers["Retry-After"] == ("10" if first == chosen else "20")


@pytest.mark.parametrize("sponsor", [[TOMBA, HUNTER]], indirect=True)
@pytest.mark.parametrize(("status", "scope", "paid"), [
    (429, None, True), (429, "team", True), (429, "endpoint", True),
    (429, "concurrency", False), (503, None, False), (403, None, False),
])
async def test_a_limit_met_after_a_miss_names_the_stop_and_safe_retry(
        free, verifiers_on, sponsor, monkeypatch, events_on, status, scope, paid):
    seen = []
    wait = None if status == 403 else 60
    sponsor["answer"] = [policy.SponsorGrant(), policy.SponsorRefusal(status, "Unavailable.", wait, scope=scope)]
    monkeypatch.setattr(call_service, "relay", _relay({"tomba-verify": [_word(None)]}, seen))
    r = await free.post(f"/call/{VERIFY}", json=ADDRESS)
    assert r.status_code == 200, r.text
    assert seen == ["tomba-verify"]
    meta = r.json()["_treg"]
    assert meta["outcome"] == "miss" and r.headers["X-Treg-Route-Stopped"] == "free_call_limit"
    assert meta.get("retry_after_s") == wait and "Unavailable." in meta["message"]
    if paid:
        assert meta["paid_retry"] == {"endpoint_id": VERIFY, "headers": {"X-Treg-Route-Exclude": "tomba"}}
    else:
        assert "paid_retry" not in meta and "paid" not in meta["message"].lower()
    parent = await _parent_meta(events_on, r)
    assert parent["free_stop"] == "free_call_limit"
    assert parent.get("free_limit_scope") == meta.get("limit_scope") == scope


@pytest.mark.parametrize("sponsor", [[TOMBA, HUNTER]], indirect=True)
async def test_a_miss_every_provider_gave_names_no_limit(clients, free, verifiers_on, sponsor, monkeypatch):
    monkeypatch.setattr(call_service, "relay", _relay(
        {"tomba-verify": [_word(None)], "hunter-verify": [_word(None)]}, []))
    r = await free.post(f"/call/{VERIFY}", json=ADDRESS)
    assert r.json()["_treg"]["outcome"] == "miss", r.text
    assert "X-Treg-Route-Stopped" not in r.headers and "paid_retry" not in r.json()["_treg"]


@pytest.mark.parametrize("sponsor", [["serpapi.google.serp.organic"]], indirect=True)
async def test_a_routed_endpoint_with_no_sponsored_child_is_not_offered(clients, free, verifiers_on, sponsor, monkeypatch):
    seen = []
    monkeypatch.setattr(call_service, "relay", _relay({}, seen))
    r = await free.post(f"/call/{VERIFY}", json=ADDRESS)
    assert r.status_code == 400, r.text
    assert r.headers["X-Treg-Error-Code"] == "sponsored_not_offered"
    assert seen == [] and sponsor["asked"] == []


@pytest.mark.parametrize("sponsor", [[TOMBA]], indirect=True)
async def test_a_pin_on_another_provider_leaves_no_sponsored_child(clients, free, verifiers_on, sponsor, monkeypatch):
    async with session_maker() as db:
        db.add(CapabilityPin(org_id=await _org_id(clients), capability="people.email.verify", provider="hunter"))
        await db.commit()
    seen = []
    monkeypatch.setattr(call_service, "relay", _relay({}, seen))
    r = await free.post(f"/call/{VERIFY}", json=ADDRESS)
    assert r.status_code == 400, r.text
    assert r.headers["X-Treg-Error-Code"] == "sponsored_not_offered"
    assert seen == [] and sponsor["asked"] == []


@pytest.mark.parametrize("header", [{"X-Treg-Route-Verify": "true"}, {"X-Treg-Route-Upgrade": "email"}])
@pytest.mark.parametrize("sponsor", [[TOMBA]], indirect=True)
async def test_options_that_ask_outside_the_plan_are_refused(clients, free, verifiers_on, sponsor, monkeypatch, header):
    seen = []
    monkeypatch.setattr(call_service, "relay", _relay({}, seen))
    r = await free.post(f"/call/{VERIFY}", json=ADDRESS, headers=header)
    assert r.status_code == 422, r.text
    assert r.json()["detail"]["error"] == "route_sponsored_unsupported"
    assert seen == [] and sponsor["asked"] == []


@pytest.mark.parametrize("sponsor", [[TOMBA]], indirect=True)
async def test_the_paid_route_is_unchanged(clients, verifiers_on, sponsor, monkeypatch, events_on):
    seen = []
    monkeypatch.setattr(call_service, "relay", _relay({"bounceban": [_bb("deliverable")]}, seen))
    r = await clients.post(f"/call/{VERIFY}", json=ADDRESS)
    assert r.status_code == 200, r.text
    assert seen == ["bounceban"] and int(r.headers["X-Treg-Cost-Micro"]) > 0
    assert sponsor["asked"] == []
    assert not {"free_stop", "free_limit_scope"}.intersection(await _parent_meta(events_on, r) or {})


@pytest.mark.parametrize("sponsor", [[TOMBA]], indirect=True)
async def test_the_main_service_forwards_it_and_mcp_names_it_the_same_way(
        clients, sponsored_service, verifiers_on, sponsor, monkeypatch):
    seen = []
    monkeypatch.setattr(call_service, "relay", _relay({"tomba-verify": [_word("valid")] * 2}, seen))
    r = await clients.post(f"/call/{VERIFY}:free", json=ADDRESS)
    assert r.status_code == 200, r.text
    assert r.headers["X-Treg-Cost-Micro"] == "0" and SPONSORED_ID.match(r.headers["X-Treg-Call-Id"])
    out = await _mcp_call(clients, {"endpoint_id": f"{VERIFY}:free", "params": ADDRESS})
    assert out["status"] == 200, out
    assert SPONSORED_ID.match(out["call_id"]) and out["cost_usd"] == 0
    assert seen == ["tomba-verify", "tomba-verify"]
    assert [ctx.endpoint_id for ctx in sponsor["asked"]] == [TOMBA, TOMBA]
    await _no_call_record()


JOBS = "treg.companies.jobs"
BOARD, PAID_JOBS = "greenhouse.companies.jobs", "hirebase.jobs.search"


@pytest.fixture
def jobs_on(monkeypatch):
    """A keyless job board priced at $0, and treg's key for a paid job search."""
    monkeypatch.setenv("TREG_PLATFORM_KEY_HIREBASE", "PLATFORM-HIREBASE-KEY")
    monkeypatch.setenv("TREG_PLATFORM_PROVIDERS", "greenhouse,hirebase")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.mark.parametrize("sponsor", [[PAID_JOBS]], indirect=True)
@pytest.mark.parametrize(("identity", "provider", "counted"), [
    ({"ats": "greenhouse", "board": "stripe"}, "greenhouse", []),
    ({"domain": "stripe.com"}, "hirebase", [PAID_JOBS]),
])
async def test_it_also_asks_children_priced_at_zero_and_counts_only_the_pools(
        clients, free, jobs_on, sponsor, monkeypatch, identity, provider, counted):
    jobs = {"jobs": [{"id": 1, "title": "Engineer", "job_title": "Engineer", "absolute_url": "https://example.com/1"}],
            "total_count": 1}
    seen: list = []
    monkeypatch.setattr(call_service, "relay", _relay_by_provider({"*": [(200, jobs)] * 3}, seen))
    r = await free.post(f"/call/{JOBS}", json=identity)
    assert r.status_code == 200, r.text
    assert r.json()["_treg"]["provider"] == provider and r.headers["X-Treg-Cost-Micro"] == "0"
    assert [ctx.endpoint_id for ctx in sponsor["asked"]] == counted
    assert len(sponsor["finished"]) == len(counted)
    await _nothing_recorded(await _org_id(clients))


@pytest.mark.parametrize("sponsor", [[PAID_JOBS]], indirect=True)
async def test_a_child_priced_at_zero_still_answers_when_no_sponsored_call_is_left(
        clients, free, jobs_on, sponsor, monkeypatch):
    sponsor["answer"] = policy.SponsorRefusal(status=429, reason="org_daily", message="Used up for today.")
    monkeypatch.setattr(call_service, "relay", _relay_by_provider({"*": [(200, {"jobs": [{"id": 1}]})]}, []))
    r = await free.post(f"/call/{JOBS}", json={"ats": "greenhouse", "board": "stripe"})
    assert r.status_code == 200, r.text
    r = await free.post(f"/call/{JOBS}", json={"domain": "stripe.com"})
    assert r.status_code == 429 and r.headers["X-Treg-Error-Code"] == "sponsored_refused"


COMPANIES = "treg.companies.search"


@pytest.fixture
def companies_on(monkeypatch, platform_on):
    for p in ("ICYPEAS", "LEADMAGIC"):
        monkeypatch.setenv(f"TREG_PLATFORM_KEY_{p}", f"PLATFORM-{p}-KEY")
    monkeypatch.setenv("TREG_PLATFORM_PROVIDERS", "icypeas,leadmagic")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.mark.parametrize(("sponsor", "limit", "fewer"), [
    ({"endpoints": ["icypeas.companies.search"], "call_max_micro": 20_000}, 100, True),
    ({"endpoints": ["leadmagic.companies-search-v3"], "call_max_micro": 10_000}, 1, False),
], indirect=["sponsor"])
async def test_the_stop_suggests_fewer_rows_only_when_one_row_fits(clients, free, companies_on, sponsor, monkeypatch, limit, fewer):
    seen = []
    monkeypatch.setattr(call_service, "relay", _relay({}, seen))
    r = await free.post(f"/call/{COMPANIES}", json={"industry": "Software Development", "limit": limit})
    assert r.status_code == 400, r.text
    detail = r.json()["detail"]
    assert detail["error"] == "sponsored_over_cap" and seen == []
    assert ("Asking for fewer results may keep it free." in detail["message"]) is fewer


BUSY = "zerobounce.people.email.verify"


@pytest.mark.parametrize("sponsor", [{"endpoints": [TOMBA, HUNTER, BUSY], "call_max_micro": 13_000}], indirect=True)
@pytest.mark.parametrize(("scope", "stopped"), [
    ("concurrency", "free_call_limit"), ("endpoint", "free_call_max"), (None, "free_call_max")])
async def test_a_busy_provider_before_the_cap_says_to_wait_not_to_pay(
        free, verifiers_on, sponsor, monkeypatch, scope, stopped):
    monkeypatch.setenv("TREG_PLATFORM_KEY_ZEROBOUNCE", "K")
    monkeypatch.setenv("TREG_PLATFORM_PROVIDERS", get_settings().platform_providers + ",zerobounce")
    get_settings.cache_clear()
    sponsor["answer"] = [policy.SponsorGrant(), policy.SponsorRefusal(429, "Wait 5 seconds.", 5, scope=scope)]
    monkeypatch.setattr(call_service, "relay", _relay({"tomba-verify": [_word(None)]}, []))
    r = await free.post(f"/call/{VERIFY}", json=ADDRESS, headers={"X-Treg-Route-Prefer": "tomba,hunter,zerobounce"})
    meta = r.json()["_treg"]
    assert [t["outcome"] for t in meta["tried"]] == ["miss", "skipped", "skipped"], meta["tried"]
    assert r.headers["X-Treg-Route-Stopped"] == stopped
    assert ("paid_retry" in meta) is (scope != "concurrency")
