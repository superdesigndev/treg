"""A row's `ceiling_param` may place the call's ceiling in the JSON body, in the provider's
credits, filled with what the call holds (AGENTS.md non-negotiable 4, proxy-model.md)."""

from __future__ import annotations

import json
from types import SimpleNamespace

import httpx
import pytest
from httpx import AsyncClient

from scripts import catalog_validate as validator
from treg import api as A
from treg.application.call import service as call_service
from treg.config import get_settings
from treg.domain.capacity import signatures
from treg.domain.catalog import stats
from treg.domain.catalog import store as catalog_store
from treg.domain.catalog.routing import health
from treg.domain.catalog.routing.plan import bills_miss

from test_marketplace_call import _DropleadsJSONStream, _balance, _entries, _telemetry

EP = "crawl4ai.web.extract.structured"
HDR = "X-Treg-Route-Max-Cost"
SENT = b'{"url": "https://example.com",  "instruction": "the page title"}'
RULE = {"in": "body", "name": "max_credits", "unit": "credit", "value": "hold"}
AT_LIMIT = {"error": "invalid_input", "reason": "max-credits: needs about 41 credits",
            "failure": {"failed_by": "caller", "retry": False}, "max_credits": 50, "estimated_credits": 41.2}


@pytest.fixture
def vendor(monkeypatch, fake_getaddrinfo):
    """treg's key for the row's provider, and an upstream that records each request it gets."""
    monkeypatch.setenv("TREG_PLATFORM_KEY_CRAWL4AI", "PLATFORM-KEY")
    monkeypatch.setenv("TREG_PLATFORM_PROVIDERS", "crawl4ai")
    get_settings.cache_clear()
    fake_getaddrinfo({"api.crawl4ai.com": ["1.1.1.1"]})
    seen: list[httpx.Request] = []
    answer = {"status": 200, "doc": {"rows": [{"title": "Example Domain"}]}, "cost": "0.150"}

    async def serve(request: httpx.Request):
        await request.aread()
        seen.append(request)
        return httpx.Response(answer["status"], stream=_DropleadsJSONStream(answer["doc"]), headers={
            "content-type": "application/json", "x-c4-cost": answer["cost"]})

    original = A.app.state.http
    upstream = httpx.AsyncClient(transport=httpx.MockTransport(serve))
    A.app.state.http = upstream
    yield SimpleNamespace(seen=seen, answer=answer)
    A.app.state.http = original
    get_settings.cache_clear()


async def _post(clients: AsyncClient, content: bytes = SENT, **headers):
    return await clients.post(f"/call/{EP}", content=content,
                              headers={"content-type": "application/json", **headers})


def test_the_row_declares_the_body_ceiling_in_credits_filled_with_its_hold():
    row = catalog_store.load().by_id[EP]
    assert row["ceiling_param"] == RULE
    assert row["cost"]["worst_case"] == 50


async def test_the_hold_is_sent_as_the_last_body_member_and_every_other_byte_is_the_callers(clients, vendor):
    response = await _post(clients)
    assert response.status_code == 200, response.text
    request, = vendor.seen
    assert request.content == SENT[:-1] + b',"max_credits":50}'
    assert request.headers["content-length"] == str(len(request.content))
    assert json.loads(request.content)["max_credits"] == 50


async def test_a_caller_ceiling_above_the_hold_does_not_raise_the_value(clients, vendor):
    response = await _post(clients, **{HDR: "0.2"})
    assert response.status_code == 200, response.text
    assert json.loads(vendor.seen[0].content)["max_credits"] == 50


async def test_a_callers_own_field_is_relayed_untouched(clients, vendor):
    own = b'{"url": "https://example.com", "max_credits": 3,\n "instruction": "the page title"}'
    response = await _post(clients, own)
    assert response.status_code == 200, response.text
    assert vendor.seen[0].content == own


async def test_params_hash_does_not_see_the_added_member(clients, vendor, monkeypatch):
    assert (await _post(clients)).status_code == 200
    capped = (await _telemetry(clients))["params_hash"]
    monkeypatch.setattr(call_service, "_call_ceiling", lambda mk, where: None)
    assert (await _post(clients)).status_code == 200
    assert b"max_credits" not in vendor.seen[1].content
    assert (await _telemetry(clients))["params_hash"] == capped
    own = SENT[:-1] + b',"max_credits":50}'
    assert (await _post(clients, own)).status_code == 200
    assert (await _telemetry(clients))["params_hash"] != capped


async def test_a_refusal_at_the_limit_is_free_and_releases_the_hold(clients, vendor):
    vendor.answer.update(status=422, doc=AT_LIMIT, cost="0.000")
    before = await _balance(clients)
    response = await _post(clients)
    assert response.status_code == 422, response.text
    assert response.json() == AT_LIMIT
    assert response.headers["x-treg-cost-micro"] == "0"
    assert await _balance(clients) == before
    kinds = [entry["kind"] for entry in await _entries(clients)]
    assert "release" in kinds and "settle" not in kinds


async def test_a_refusal_that_reports_a_charge_settles_it_within_the_hold(clients, vendor):
    vendor.answer.update(status=422, doc=AT_LIMIT, cost="3.200")
    before = await _balance(clients)
    response = await _post(clients)
    assert response.status_code == 422, response.text
    assert response.json() == AT_LIMIT
    assert response.headers["x-treg-cost-micro"] == "3200"
    assert before - await _balance(clients) == 3_200
    kinds = [entry["kind"] for entry in await _entries(clients)]
    assert kinds.count("settle") == 1 and "release" not in kinds
    row = await _telemetry(clients)
    assert (row["cost_observed_micro"], row["cost_charged_micro"]) == (3_200, 3_200)


@pytest.mark.parametrize(("doc", "cost", "charged"), [
    ({"rows": [{"title": "Example Domain"}]}, "50.000", 50_000),   # an answer charged at the limit
    ({"rows": [{"title": "Example Domain"}]}, "0.150", 150),
    ({"rows": []}, "0.150", 150),                                  # an empty list is an answer
])
async def test_an_answer_settles_at_the_reported_charge(clients, vendor, doc, cost, charged):
    vendor.answer.update(doc=doc, cost=cost)
    before = await _balance(clients)
    response = await _post(clients)
    assert response.status_code == 200, response.text
    assert response.headers["x-treg-cost-micro"] == str(charged)
    assert before - await _balance(clients) == charged <= 50_000


def test_a_miss_stays_free_in_the_plan_and_on_the_routed_row():
    cat = catalog_store.load()
    assert bills_miss(cat.by_id[EP]["cost"]) is False
    routed = cat.by_id["treg.web.extract.structured"]
    assert EP in routed["routed_children"] and EP not in routed["miss_billed_by"]
    assert cat.adapters[EP].verified


def test_a_refusal_at_the_limit_is_held_against_nobody():
    body = json.dumps(AT_LIMIT).encode()
    assert signatures.classify("crawl4ai", 422, {}, body) is None
    assert signatures.classify("crawl4ai", 422, {"x-c4-cost": "3.200"}, body) is None
    assert stats.decided(422, None, None, False) == (False, False)
    assert health.failed_status(422) is False


def _mk(**over):
    base = dict(endpoint_id=EP, provider="crawl4ai", tier="platform", max_cost_micro=None,
                held_micro=50_000, reported_charge_unit_micro=1_000)
    return SimpleNamespace(**(base | over))


@pytest.mark.parametrize(("over", "sent"), [
    ({}, ("max_credits", "50")),
    ({"max_cost_micro": 20_000}, ("max_credits", "20")),          # a smaller caller ceiling lowers it
    ({"max_cost_micro": 900_000}, ("max_credits", "50")),         # a larger one never raises it
    ({"held_micro": 1_234, "reported_charge_unit_micro": 1_880}, ("max_credits", "0.656382")),  # rounded down
    ({"tier": "credential"}, None),                               # the hold and the rate are treg's
    ({"tier": "credential", "max_cost_micro": 20_000}, None),
    ({"reported_charge_unit_micro": 0}, None),
])
def test_the_value_is_the_hold_in_credits_lowered_to_a_smaller_caller_ceiling(over, sent):
    assert call_service._call_ceiling(_mk(**over), "body") == sent
    assert call_service._call_ceiling(_mk(**over), "query") is None
    assert call_service._ceiling_query(_mk(**over), ()) == ()


def test_a_margin_lowers_the_callers_share_before_it_is_compared(monkeypatch):
    monkeypatch.setattr(get_settings(), "platform_margin", 0.25)
    assert call_service._call_ceiling(_mk(max_cost_micro=20_000), "body") == ("max_credits", "16")


@pytest.mark.parametrize(("body", "out"), [
    (b'{"a": 1}', b'{"a": 1,"m":5}'),
    (b'{"a": {"b": [1, 2]}}\n ', b'{"a": {"b": [1, 2]},"m":5}'),
    (b"{}", b'{"m":5}'),
    (b'{"m": null}', None),
    (b'{"a": 1, "m": 2, "m": 3}', None),
    (b"[1, 2]", None),
    (b'"text"', None),
    (b"not json", None),
    (b"\xff\xfe", None),
    (b"", None),
])
def test_ceiling_body_adds_one_top_level_member_or_nothing(body, out):
    assert call_service.ceiling_body(body, "m", "5") == out


def test_a_query_rule_without_a_caller_ceiling_still_sends_nothing(monkeypatch):
    cat = catalog_store.Catalog(
        by_id={"demo.one": {"provider": "demo", "cost": {"type": "per_call", "value": 1}}},
        ceiling_params={"demo": {"in": "query", "name": "max_cost_usd", "unit": "usd"}})
    monkeypatch.setattr(catalog_store, "load", lambda **kwargs: cat)
    mk = SimpleNamespace(endpoint_id="demo.one", provider="demo", tier="platform", max_cost_micro=None,
                         held_micro=50_000, reported_charge_unit_micro=1_000)
    assert call_service._ceiling_query(mk, ()) == ()
    mk.max_cost_micro = 3_000
    assert call_service._ceiling_query(mk, ()) == (("max_cost_usd", "0.003"),)
    assert call_service._call_ceiling(mk, "body") is None
    assert call_service.ceiling_query("demo.one", "demo", 3_000, ()) == (("max_cost_usd", "0.003"),)


_INPUT = {"bodyType": "json", "body": {"max_credits": {"type": "number", "required": False}}}


@pytest.mark.parametrize(("rule", "currency", "input_schema", "ok"), [
    (RULE, "credit", _INPUT, True),
    ({"in": "body", "name": "max_credits", "unit": "usd"}, "USD", _INPUT, True),
    ({"in": "query", "name": "cap", "unit": "credit", "value": "hold"}, "credit", None, True),
    (RULE, "USD", _INPUT, False),                                   # credits need a credit price
    (RULE, "credit", {"bodyType": "json", "body": {}}, False),      # the row declares the field
    (RULE, "credit", {"bodyType": "form", "body": _INPUT["body"]}, False),
    (RULE | {"value": "estimate"}, "credit", _INPUT, False),
    (RULE | {"in": "header"}, "credit", _INPUT, False),
])
def test_a_row_rule_may_name_the_body_credits_and_the_hold(rule, currency, input_schema, ok):
    errors: list[str] = []
    validator.check_ceiling_param(rule, "x", errors, prefix="cost.ceiling_param",
                                  cost={"currency": currency}, input_schema=input_schema)
    assert (errors == []) is ok, errors


def test_a_v2_row_takes_the_rule_under_the_same_checks():
    row = {"id": "demo.one", "price": {"value": "1", "currency": "credit", "unit": "call"},
           "input": _INPUT, "ceiling_param": RULE}
    errors: list[str] = []
    validator.check_v2_row(row, "demo", "core", {}, "x", errors)
    assert errors == []
    validator.check_v2_row(row | {"input": {"bodyType": "json", "body": {}}}, "demo", "core", {}, "x", errors)
    assert any("in: body needs a JSON body" in e for e in errors)


@pytest.mark.parametrize("rule", [RULE, {"in": "query", "name": "cap", "unit": "credit"},
                                  {"in": "query", "name": "cap", "unit": "usd", "value": "hold"}])
def test_a_file_header_rule_stays_a_usd_query_pair(rule):
    errors: list[str] = []
    validator.check_ceiling_param(rule, "x", errors, prefix="ceiling_param")
    assert errors
