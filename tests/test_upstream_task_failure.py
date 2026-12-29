"""A provider that reports a failure INSIDE a 2xx answer (its own `expect` success rule fails, e.g.
a DataForSEO task status other than 20000) did not answer the question. The charge still settles on
what the provider reported; what changes is that treg never calls the answer found: not in the hit
verdict, not in the archive, not to the router, and the caller is told."""
import copy
import json
from pathlib import Path

import pytest

from treg import archive
from treg.application.call import service as call_service
from treg.application.call.route import child_outcome
from treg.config import get_settings
from treg.domain.catalog import store as catalog_store
from treg.domain.catalog.results import classify, fails_expect, judged_outcome
from test_routing import _relay_by_provider
from test_wiza import _balance

EP = "dataforseo.google.serp.organic"


def _example(eid: str) -> dict:
    root = Path(catalog_store.__file__).parents[2] / "catalog" / "examples"
    return json.loads((root / f"{eid}.json").read_text())


def _task_failed(doc: dict, code: int = 40101, message: str = "Internal SE Server Error.") -> dict:
    """The same envelope with its only task failed: HTTP 200, envelope 20000, a priced task, no result."""
    doc = copy.deepcopy(doc)
    doc["tasks_error"] = 1
    task = doc["tasks"][0]
    task.update(status_code=code, status_message=message, result_count=0, result=None)
    return doc


def _no_results(doc: dict) -> dict:
    """DataForSEO's billed empty-answer code: HTTP 200, task 40102, result_count 1, items null."""
    doc = copy.deepcopy(doc)
    doc["tasks_error"] = 0
    task = doc["tasks"][0]
    task.update(status_code=40102, status_message="No Search Results.", result_count=1)
    task["result"][0].update(items_count=0, items=None)
    return doc


def _null_items_ok(doc: dict) -> dict:
    """HTTP 200, task 20000, with result[0].items set to null instead of an empty list."""
    doc = copy.deepcopy(doc)
    doc["tasks"][0]["result"][0].update(items_count=0, items=None)
    return doc


def _shown(doc: dict) -> dict:
    """The answer a caller on treg's key receives: the provider's, without what it charged."""
    doc = copy.deepcopy(doc)
    del doc["cost"], doc["tasks"][0]["cost"]
    return doc


FOUND = _example(EP)
FAILED = _task_failed(FOUND)
NO_RESULTS = _no_results(FOUND)
NULL_ITEMS_OK = _null_items_ok(FOUND)


def test_a_failed_expect_rule_is_never_a_found_answer():
    found = classify(EP, 200, json.dumps(FOUND).encode())
    assert found.state == "found" and found.hit is True
    failed = classify(EP, 200, json.dumps(FAILED).encode())
    assert failed.state == "error" and failed.reason == "expect_failed"
    assert failed.hit is None, "a failed task says nothing about whether the thing exists"
    assert fails_expect(EP, json.dumps(FAILED).encode()) == "tasks.0.status_code=40101"
    assert fails_expect(EP, json.dumps(FOUND).encode()) is None
    assert fails_expect(EP, b"not json") is None, "an unreadable body is not judged"


def test_a_billed_no_results_task_is_an_empty_answer_not_a_failure():
    for doc in (NO_RESULTS, NULL_ITEMS_OK):
        raw = json.dumps(doc).encode()
        assert fails_expect(EP, raw) is None
        res = classify(EP, 200, raw)
        assert res.state == "empty" and res.hit is False
        assert judged_outcome(EP, 200, raw) == "miss"
    failed_raw = json.dumps(FAILED).encode()
    assert classify(EP, 200, failed_raw).reason == "expect_failed"
    assert judged_outcome(EP, 200, failed_raw) == "error"


def test_a_value_the_expect_rule_lists_as_a_miss_is_an_answer(monkeypatch):
    ep = catalog_store.load().by_id[EP]
    monkeypatch.setitem(ep, "expect", {**ep["expect"], "op": "in", "value": [20000, 40101]})
    failed = json.dumps(FAILED).encode()
    assert fails_expect(EP, failed) is None
    assert classify(EP, 200, failed).reason != "expect_failed", "the adapter judges a declared miss"
    other = json.dumps(_task_failed(FOUND, code=50000)).encode()
    assert fails_expect(EP, other) == "tasks.0.status_code=50000", "an unlisted value still fails"

@pytest.fixture
def dfs_platform(monkeypatch):
    monkeypatch.setenv("TREG_PLATFORM_KEY_DATAFORSEO", "login:password")
    monkeypatch.setenv("TREG_PLATFORM_KEY_ANYAPI", "PLATFORM-ANYAPI")
    monkeypatch.setenv("TREG_PLATFORM_PROVIDERS", "dataforseo,anyapi")
    get_settings.cache_clear()
    s = get_settings()
    monkeypatch.setattr(s, "archive_mode", "serve")
    monkeypatch.setattr(s, "archive_serve_endpoints", EP)
    monkeypatch.setattr(s, "archive_serve_percent", 100)
    yield
    get_settings.cache_clear()


async def test_a_task_failure_is_charged_as_reported_flagged_and_never_replayed(clients, dfs_platform, monkeypatch):
    seen = []
    body = [{"keyword": "coffee", "location_code": 2840, "language_code": "en"}]
    monkeypatch.setattr(call_service, "relay", _relay_by_provider(
        {"dataforseo": [(200, FAILED), (200, FOUND)]}, seen))
    first = await clients.post(f"/call/{EP}", json=body)
    await archive.drain()
    assert first.status_code == 200 and first.json() == _shown(FAILED), "only the reported charge is removed"
    assert first.headers["x-treg-cost-micro"] == "2000", "settles on what the provider reported"
    assert first.headers["x-treg-upstream-failed"] == "tasks.0.status_code=40101"
    # The same question again: the stored failure is not an answer, so the provider is asked.
    second = await clients.post(f"/call/{EP}", json=body)
    await archive.drain()
    assert len(seen) == 2 and second.headers.get("x-treg-cache") != "hit"
    assert second.json() == _shown(FOUND) and "x-treg-upstream-failed" not in second.headers
    # A found answer is still archived and served as before.
    third = await clients.post(f"/call/{EP}", json=body)
    assert len(seen) == 2 and third.headers.get("x-treg-cache") == "hit" and third.json() == _shown(FOUND)


async def test_a_charged_task_failure_is_replayed_under_its_idempotency_key(clients, dfs_platform, monkeypatch):
    seen = []
    body = [{"keyword": "coffee", "location_code": 2840, "language_code": "en"}]
    monkeypatch.setattr(call_service, "relay", _relay_by_provider(
        {"dataforseo": [(200, FAILED), (200, FOUND)]}, seen))
    first = await clients.post(f"/call/{EP}", json=body, headers={"Idempotency-Key": "k1"})
    again = await clients.post(f"/call/{EP}", json=body, headers={"Idempotency-Key": "k1"})
    assert first.headers["x-treg-cost-micro"] == "2000"
    assert len(seen) == 1 and again.headers["x-treg-idempotent-replay"] == "true", \
        "the provider charged for the failure, so a retry under the same key must not pay again"
    assert again.json() == _shown(FAILED)


async def test_an_unconfirmed_settlement_keeps_the_failure_under_its_key(clients, dfs_platform, monkeypatch):
    """The settle commit lands but its acknowledgement is lost: the call reads zero and the ledger
    holds the charge. The label must stay, or a retry pays the provider a second time."""
    real = call_service._platform_settle

    async def lost_ack(mk, *args, finalized=None, **kwargs):
        await real(mk, *args, **kwargs)
        return 0, None

    monkeypatch.setattr(call_service, "_platform_settle", lost_ack)
    seen = []
    monkeypatch.setattr(call_service, "relay", _relay_by_provider(
        {"dataforseo": [(200, FAILED), (200, FOUND)]}, seen))
    body = [{"keyword": "coffee", "location_code": 2840, "language_code": "en"}]
    before = await _balance(clients)
    for _ in range(2):
        r = await clients.post(f"/call/{EP}", json=body, headers={"Idempotency-Key": "k1"})
        assert r.json() == _shown(FAILED)
    assert len(seen) == 1 and r.headers["x-treg-idempotent-replay"] == "true"
    assert before - await _balance(clients) == 2000, "the provider's charge lands once"


async def test_a_reported_cost_the_balance_did_not_cover_keeps_the_key(clients, dfs_platform, monkeypatch):
    """The provider reported a charge for the failed task, but the team's balance covered none of
    it: the call cost the provider account all the same, so a retry must not pay it again."""
    from treg.application.call import settle as call_settle
    real = call_settle.ledger.settle_in_transaction

    async def shortfall(db, call_id, actual_micro, *args, **kwargs):
        return await real(db, call_id, 0, *args, **kwargs)

    monkeypatch.setattr(call_settle.ledger, "settle_in_transaction", shortfall)
    seen = []
    monkeypatch.setattr(call_service, "relay", _relay_by_provider(
        {"dataforseo": [(200, FAILED), (200, FOUND)]}, seen))
    body = [{"keyword": "coffee", "location_code": 2840, "language_code": "en"}]
    before = await _balance(clients)
    first = await clients.post(f"/call/{EP}", json=body, headers={"Idempotency-Key": "k1"})
    assert first.headers["x-treg-cost-micro"] == "0"
    again = await clients.post(f"/call/{EP}", json=body, headers={"Idempotency-Key": "k1"})
    assert len(seen) == 1 and again.headers["x-treg-idempotent-replay"] == "true"
    assert again.json() == _shown(FAILED) and await _balance(clients) == before


JOA = "justoneapi.xiaohongshu-search-note-v2"
JOA_FAILED = {"code": 301, "message": "COLLECT FAILED, SEND REQUEST AGAIN", "data": None}
JOA_FOUND = {"code": 0, "message": None, "data": {"items": [{"id": "n1"}]}}


@pytest.fixture
def joa_platform(monkeypatch):
    monkeypatch.setenv("TREG_PLATFORM_KEY_JUSTONEAPI", "token")
    monkeypatch.setenv("TREG_PLATFORM_PROVIDERS", "justoneapi")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


async def test_a_free_task_failure_is_not_replayed_under_its_idempotency_key(clients, joa_platform, monkeypatch):
    seen = []
    monkeypatch.setattr(call_service, "relay", _relay_by_provider(
        {"justoneapi": [(200, JOA_FAILED), (200, JOA_FOUND)]}, seen))
    params, headers = {"keyword": "coffee"}, {"Idempotency-Key": "k1"}
    first = await clients.get(f"/call/{JOA}", params=params, headers=headers)
    assert first.headers["x-treg-cost-micro"] == "0"
    assert first.headers["x-treg-upstream-failed"] == "code=301"
    again = await clients.get(f"/call/{JOA}", params=params, headers=headers)
    assert len(seen) == 2 and "x-treg-idempotent-replay" not in again.headers, \
        "nothing was charged, so the retry asks the provider again"
    assert again.json() == JOA_FOUND
    third = await clients.get(f"/call/{JOA}", params=params, headers=headers)
    assert len(seen) == 2 and third.headers["x-treg-idempotent-replay"] == "true"
    assert third.json() == JOA_FOUND


async def test_a_no_results_task_is_charged_as_reported_and_never_served_from_the_archive(
    clients, dfs_platform, monkeypatch
):
    seen = []
    body = [{"keyword": "qzxv-no-results-probe", "location_code": 2840, "language_code": "en"}]
    monkeypatch.setattr(call_service, "relay", _relay_by_provider(
        {"dataforseo": [(200, NO_RESULTS), (200, FOUND)]}, seen))
    first = await clients.post(f"/call/{EP}", json=body)
    await archive.drain()
    assert first.status_code == 200 and first.json() == _shown(NO_RESULTS), "only the reported charge is removed"
    assert first.headers["x-treg-cost-micro"] == "2000", "settles on what the provider reported"
    assert "x-treg-upstream-failed" not in first.headers
    second = await clients.post(f"/call/{EP}", json=body)
    await archive.drain()
    assert len(seen) == 2 and second.headers.get("x-treg-cache") != "hit"
    assert second.json() == _shown(FOUND)


async def test_the_router_treats_a_task_failure_as_a_miss_and_asks_the_next_provider(clients, dfs_platform, monkeypatch):
    seen = []
    monkeypatch.setattr(call_service, "relay", _relay_by_provider({
        "dataforseo": [(200, FAILED), (200, FAILED)],
        "*": [(200, {"output": {"data": {"results": [{"title": "t", "link": "https://example.com"}]}}})],
    }, seen))
    r = await clients.post("/call/treg.google.serp.organic", json={"q": "coffee"},
                           headers={"X-Treg-Route-Prefer": "dataforseo,anyapi"})
    assert r.status_code == 200, r.text
    tried = r.json()["_treg"]["tried"]
    # Both DataForSEO organic routes fail the same way; each is a miss that settled on its reported
    # cost, and the waterfall goes on to the next provider exactly as it does after any miss.
    assert [s[0] for s in seen] == ["dataforseo", "dataforseo", "*"]
    for attempt in tried[:2]:
        assert attempt["outcome"] == "miss" and "tasks.0.status_code=40101" in attempt["detail"]
        assert attempt["charged_micro"] == 2000
    assert r.json()["_treg"]["provider"] == "anyapi"


async def test_a_billed_task_failure_nobody_else_answered_is_route_failed_and_free(clients, dfs_platform, monkeypatch):
    seen = []
    monkeypatch.setattr(call_service, "relay", _relay_by_provider({
        "dataforseo": [(200, FAILED), (200, FAILED)], "*": [(503, {"error": "down"})]}, seen))
    before = await _balance(clients)
    r = await clients.post("/call/treg.google.serp.organic", json={"q": "coffee"},
                           headers={"X-Treg-Route-Prefer": "dataforseo,anyapi"})
    assert [s[0] for s in seen] == ["dataforseo", "dataforseo", "*"], "the walk is unchanged"
    detail = r.json()["detail"]
    assert (r.status_code, detail["error"], detail["charged_micro"]) == (502, "route_failed", 0)
    assert [t["outcome"] for t in detail["tried"]] == ["miss", "miss", "error"]
    assert await _balance(clients) == before


@pytest.fixture
def x_search_platform(monkeypatch):
    for name in ("ANYAPI", "TIKHUB", "JUSTONEAPI"):
        monkeypatch.setenv(f"TREG_PLATFORM_KEY_{name}", "token")
    monkeypatch.setenv("TREG_PLATFORM_PROVIDERS", "anyapi,tikhub,justoneapi")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.mark.parametrize("last, status", [
    (JOA_FAILED, 502),
    ({"code": 0, "message": None, "data": {"timeline": [], "next_cursor": None}}, 200),
])
async def test_a_search_is_a_miss_only_when_a_provider_ran_it(clients, x_search_platform, monkeypatch, last, status):
    seen = []
    monkeypatch.setattr(call_service, "relay", _relay_by_provider({
        "anyapi": [(429, {"error": "this API is at capacity right now", "code": "lane_capacity_full"})],
        "tikhub": [(400, {"detail": {"code": 400, "message": "Request failed. Please retry."}})],
        "justoneapi": [(200, last)],
    }, seen))
    r = await clients.post("/call/treg.x.search.posts", json={"q": "notion"},
                           headers={"X-Treg-Route-Prefer": "anyapi,tikhub,justoneapi"})
    assert [s[0] for s in seen] == ["anyapi", "tikhub", "justoneapi"]
    assert r.status_code == status, r.text
    if status == 502:
        detail = r.json()["detail"]
        assert detail["error"] == "route_failed" and detail["charged_micro"] == 0
        assert "code=301" in detail["tried"][-1]["detail"]
    else:
        assert r.json()["_treg"]["outcome"] == "miss" and r.json()["_treg"]["incomplete"] is True


async def test_a_next_page_the_provider_failed_to_fetch_is_not_the_last_page(clients, x_search_platform, monkeypatch):
    def page(tweet: str, cursor: str | None) -> dict:
        return {"code": 0, "message": None, "data": {"timeline": [{"tweet_id": tweet}], "next_cursor": cursor}}
    seen = []
    monkeypatch.setattr(call_service, "relay", _relay_by_provider(
        {"justoneapi": [(200, page("1", "c2")), (200, JOA_FAILED), (200, page("2", None))]}, seen))
    first = await clients.post("/call/treg.x.search.posts", json={"q": "notion"},
                               headers={"X-Treg-Route-Prefer": "justoneapi"})
    body = {"q": "notion", "cursor": first.json()["output"]["next_cursor"]}
    before = await _balance(clients)
    failed = await clients.post("/call/treg.x.search.posts", json=body, headers={"Idempotency-Key": "p2"})
    assert failed.status_code == 502 and failed.json()["detail"]["error"] == "route_failed", failed.text
    assert await _balance(clients) == before
    again = await clients.post("/call/treg.x.search.posts", json=body, headers={"Idempotency-Key": "p2"})
    assert again.status_code == 200 and again.json()["output"]["posts"] == [{"tweet_id": "2"}], again.text
    assert [s[0] for s in seen] == ["justoneapi"] * 3, "a page stays with the provider that served the first"


@pytest.mark.parametrize("eid, status, raw, answered", [
    ("justoneapi.twitter-search-v1", 200, json.dumps(JOA_FAILED).encode(), False),
    ("justoneapi.twitter-search-v1", 200, b"<html>busy</html>", False),
    ("justoneapi.twitter-search-v1", 204, b"", True),
    ("justoneapi.twitter-search-v1", 200, b'{"code": 0, "data": {"timeline": []}}', True),
    ("serpapi.google.serp.organic", 200,
     b'{"error": "Google hasn\'t returned any results for this query."}', True),
])
def test_which_misses_are_answers(eid, status, raw, answered):
    cat = catalog_store.load()
    ep = cat.by_id[eid]
    outcome = child_outcome(ep, cat.contracts[ep["capability"]], cat.adapters[eid], status, raw, tier="platform")
    assert (outcome.kind, outcome.answered) == ("miss", answered)


async def test_mcp_says_the_provider_reported_a_failure(clients, dfs_platform, monkeypatch):
    from test_mcp import _call_tool, mcp_session

    monkeypatch.setattr(call_service, "relay", _relay_by_provider({"dataforseo": [(200, FAILED)]}, []))
    token = clients.headers["X-Treg-Token"]
    async with mcp_session(clients) as c:
        out = await _call_tool(c, "call", {"endpoint_id": EP, "params": [{"keyword": "coffee"}]}, token=token)
    assert out["status"] == 200 and out["body"] == _shown(FAILED) and out["cost_usd"] == 0.002
    assert out["upstream_failed"] == "tasks.0.status_code=40101"
    assert "reported this request as failed" in out["hint"]


@pytest.mark.parametrize("json_mode", [False, True])
def test_treg_call_says_the_provider_reported_a_failure(monkeypatch, capsys, json_mode):
    from types import SimpleNamespace

    import httpx

    from treg import cli

    response = httpx.Response(200, json=FAILED, headers={
        "X-Treg-Cost-Micro": "2000", "X-Treg-Call-Id": "abc", "X-Treg-Upstream-Failed": "tasks.0.status_code=40101"})

    class FakeClient:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def request(self, *args, **kwargs):
            return response

    monkeypatch.setattr(cli, "_client", lambda cfg, **k: FakeClient())
    monkeypatch.setattr(cli, "_JSON_OVERRIDE", json_mode)
    cli.cmd_call(SimpleNamespace(target=EP, path="", method="POST", query=[], data=None, file=None,
                                 content_type=None, header=[], upload=[]), {})
    out = capsys.readouterr()
    if json_mode:
        assert json.loads(out.out)["_treg"]["upstream_failed"] == "tasks.0.status_code=40101"
    else:
        assert json.loads(out.out) == FAILED, "stdout stays the exact body"
        assert "reported this request as failed (tasks.0.status_code=40101)" in out.err


async def test_a_declared_miss_replays_under_its_idempotency_key(clients, monkeypatch):
    """A status the row's miss rule names is the answer, not a failure: it settles free and a
    same-key retry gets it back rather than a fresh, possibly paid, lookup."""
    monkeypatch.setenv("TREG_PLATFORM_KEY_ICYPEAS", "token")
    monkeypatch.setenv("TREG_PLATFORM_PROVIDERS", "icypeas")
    get_settings.cache_clear()
    miss, found = {"status": "NOT_FOUND", "result": None}, {"status": "FOUND", "result": "https://x"}
    seen = []
    monkeypatch.setattr(call_service, "relay", _relay_by_provider(
        {"icypeas": [(200, miss), (200, found)]}, seen))
    body, headers = {"companyOrDomain": "example.com"}, {"Idempotency-Key": "icy-1"}
    before = await _balance(clients)
    first = await clients.post("/call/icypeas.companies.profile.url", json=body, headers=headers)
    again = await clients.post("/call/icypeas.companies.profile.url", json=body, headers=headers)
    get_settings.cache_clear()
    assert first.json() == miss and "x-treg-upstream-failed" not in first.headers
    assert first.headers["x-treg-cost-micro"] == "0" and await _balance(clients) == before
    assert len(seen) == 1 and again.headers["x-treg-idempotent-replay"] == "true"
    assert again.json() == miss


GETLEADS = "getleadsio.people.enrich.from_email"
GL_FOUND = {"results": [{"success": True, "data": {"email": "a@example.com"}}], "credits_exhausted": False}
GL_MISS = {"results": [{"success": False}], "credits_exhausted": False}
GL_SKIPPED = {"results": [{"success": False, "skipped_reason": "credits_exhausted"}], "credits_exhausted": True}


@pytest.mark.parametrize("doc, state", [
    (GL_FOUND, "found"),
    (GL_MISS, "empty"),
    (GL_SKIPPED, "error"),
    ({"results": [{"success": False}], "credits_exhausted": True}, "error"),
    ({"results": [{"success": False, "skipped_reason": "invalid_input"}]}, "error"),
])
def test_a_skipped_getleads_item_is_a_failure_not_a_miss(doc, state):
    assert classify(GETLEADS, 200, json.dumps(doc).encode()).state == state


@pytest.mark.parametrize("doc, replayed", [(GL_MISS, True), (GL_SKIPPED, False)])
async def test_only_a_completed_getleads_miss_replays(clients, monkeypatch, doc, replayed):
    """A completed no-match is the answer; an item GetLeads skipped never ran, so a same-key retry
    asks again."""
    monkeypatch.setenv("TREG_PLATFORM_KEY_GETLEADSIO", "token")
    monkeypatch.setenv("TREG_PLATFORM_PROVIDERS", "getleadsio")
    get_settings.cache_clear()
    seen = []
    monkeypatch.setattr(call_service, "relay", _relay_by_provider(
        {"getleads.io": [(200, doc), (200, GL_FOUND)]}, seen))
    body, headers = {"items": [{"email": "a@example.com"}]}, {"Idempotency-Key": "gl-1"}
    before = await _balance(clients)
    first = await clients.post(f"/call/{GETLEADS}", json=body, headers=headers)
    again = await clients.post(f"/call/{GETLEADS}", json=body, headers=headers)
    get_settings.cache_clear()
    assert first.json() == doc and first.headers["x-treg-cost-micro"] == "0"
    assert ("x-treg-upstream-failed" in first.headers) is not replayed
    if replayed:
        assert len(seen) == 1 and again.json() == doc and await _balance(clients) == before
    else:
        assert len(seen) == 2 and again.json() == GL_FOUND


ZB_FINDER = "zerobounce.people.email.find"


@pytest.mark.parametrize("confidence", ["undetermined", "UNDETERMINED"])
@pytest.mark.parametrize("reason", ["", "There is no domain assigned for this company name."])
async def test_an_undetermined_company_name_lookup_is_a_free_replayed_miss(clients, monkeypatch, confidence, reason):
    """A company_name-only Email Finder lookup answers in Domain Search's shape (`confidence`, either
    case); undetermined is a completed free answer, so a same-key retry replays it."""
    miss = {"domain": "", "company_name": "Zero Bounce", "format": "unknown", "confidence": confidence,
            "did_you_mean": "", "failure_reason": reason, "other_domain_formats": []}
    monkeypatch.setenv("TREG_PLATFORM_KEY_ZEROBOUNCE", "token")
    monkeypatch.setenv("TREG_PLATFORM_PROVIDERS", "zerobounce")
    get_settings.cache_clear()
    seen = []
    monkeypatch.setattr(call_service, "relay", _relay_by_provider({"zerobounce": [(200, miss)]}, seen))
    params, headers = {"company_name": "Zero Bounce", "first_name": "Ada"}, {"Idempotency-Key": "zb-1"}
    before = await _balance(clients)
    first = await clients.get(f"/call/{ZB_FINDER}", params=params, headers=headers)
    again = await clients.get(f"/call/{ZB_FINDER}", params=params, headers=headers)
    get_settings.cache_clear()
    assert first.json() == miss and "x-treg-upstream-failed" not in first.headers
    assert first.headers["x-treg-cost-micro"] == "0"
    assert len(seen) == 1 and again.headers["x-treg-idempotent-replay"] == "true"
    assert again.json() == miss and await _balance(clients) == before


HARVEST_POSTS = "harvestapi.linkedin.user.posts"
HARVEST_ERROR = {"status": 400, "error": 'Query parameter "paginationToken" is required for page 2 and later'}
HARVEST_FOUND = {"status": 200, "elements": [{"id": "1"}], "pagination": {"totalElements": 1}}


def test_an_error_rule_match_is_flagged_by_fails_outcome():
    """The issue: an endpoint with an `error` rule (not `expect`) wasn't flagging upstream_failed.
    See https://github.com/superdesigndev/treg/issues/3262.

    fails_expect only checks `expect` rules; fails_outcome checks both `expect` and `error` rules.
    Direct calls (service.py) use fails_outcome so error rule matches are flagged."""
    from treg.domain.catalog.results import fails_outcome

    # fails_expect only checks expect rules, so it returns None for error-rule endpoints
    assert fails_expect(HARVEST_POSTS, json.dumps(HARVEST_ERROR).encode()) is None
    assert fails_expect(HARVEST_POSTS, json.dumps(HARVEST_FOUND).encode()) is None

    # fails_outcome checks both expect and error rules
    assert fails_outcome(HARVEST_POSTS, json.dumps(HARVEST_ERROR).encode()) is not None
    assert fails_outcome(HARVEST_POSTS, json.dumps(HARVEST_FOUND).encode()) is None

    # The body alone should show this is an error outcome
    result = classify(HARVEST_POSTS, 200, json.dumps(HARVEST_ERROR).encode())
    assert result.state == "error", "judge() correctly identifies the error"
