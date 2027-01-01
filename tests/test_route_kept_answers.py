"""An answer a routed call already paid for reaches the caller however the walk ends, and a walk
that asked nobody names the real cause."""

from __future__ import annotations

import json

import httpx
import pytest
from sqlalchemy import select

from treg.application.call import route as call_route
from treg.application.call import service as call_service
from treg.application.call.types import ResolutionFailed
from treg.config import get_settings
from treg.domain import money as ledger
from treg.domain.catalog import store as catalog_store
from treg.infra.db import session_maker
from treg.infra.upstream import relay as call_relay
from treg.models import AsyncTaskRecord, Hold, LedgerEntry, Org

from test_marketplace_call import _balance, platform_on  # noqa: F401
from test_org_endpoint_quota_call import _enable
from test_route_decisive import _word
from test_route_domain_match import TOMBA_OFF, _hunter
from test_route_verify import ASK, FIND, TOMBA_FIND_PRICE, VERIFY, _relay, verifiers_on  # noqa: F401
from test_routing import _ERROR_DOCUMENT, _relay_by_provider
from test_sponsored_call import forwarding, free, sponsor  # noqa: F401

EXTRACT = "treg.web.extract"
PAGE = {"url": "https://shop.example/p/9"}
WALL = "Recaptcha requires verification. I'm not a robot. reCAPTCHA Privacy - Terms"
STRICT_DOMAIN = {"X-Treg-Route-Domain-Match": "strict"}
VERIFYING = {"id": "bb-1", "status": "verifying"}


@pytest.fixture
def providers(monkeypatch, platform_on):
    def on(*names):
        for name in names:
            monkeypatch.setenv(f"TREG_PLATFORM_KEY_{name.upper()}", f"PLATFORM-{name.upper()}-KEY")
        monkeypatch.setenv("TREG_PLATFORM_KEY_TOMBA_SECRET", "PLATFORM-TOMBA-SECRET")
        monkeypatch.setenv("TREG_PLATFORM_PROVIDERS", ",".join(names))
        get_settings.cache_clear()
        return {"X-Treg-Route-Prefer": ",".join(names)}
    yield on
    get_settings.cache_clear()


async def _settled(call_id: str) -> dict[str, int]:
    async with session_maker() as db:
        rows = (await db.execute(select(LedgerEntry).where(LedgerEntry.kind == "settle"))).scalars().all()
    return {e.call_id.removeprefix(call_id): -e.amount_micro for e in rows if e.amount_micro}


async def _holds() -> list[Hold]:
    async with session_maker() as db:
        return list((await db.execute(select(Hold))).scalars().all())


OFF_DOMAIN = (FIND, ASK, STRICT_DOMAIN, ("tomba", "hunter"), TOMBA_OFF)
BILLED_MISS = (EXTRACT, PAGE, {}, ("firecrawl", "linkup"), (200, _ERROR_DOCUMENT))
KEPT = pytest.mark.parametrize("job,body,headers,names,first", [OFF_DOMAIN, BILLED_MISS],
                               ids=["off-domain", "billed-miss"])


def _assert_kept(r, names, first):
    assert r.status_code == 200, r.text
    meta = r.json()["_treg"]
    assert meta["provider"] == names[0] and r.json()["raw"] == first[1]
    assert meta["charged_micro"] == int(r.headers["X-Treg-Cost-Micro"]) > 0
    return meta


@KEPT
async def test_a_refused_next_reserve_returns_the_answer_already_paid_for(
    clients, providers, monkeypatch, job, body, headers, names, first,
):
    prefer = providers(*names)
    org_id = (await clients.get("/orgs")).json()[0]["org_id"]
    seen = []
    answer = _relay_by_provider({names[0]: [first]}, seen)

    async def relay(*args, **kwargs):
        response = await answer(*args, **kwargs)
        async with session_maker() as db:
            left = (await db.execute(select(Org.balance_micro).where(Org.id == org_id))).scalar_one()
            await ledger.reserve(db, org_id, "elsewhere", left)
        return response

    monkeypatch.setattr(call_service, "relay", relay)
    r = await clients.post(f"/call/{job}", json=body, headers={**headers, **prefer})
    meta = _assert_kept(r, names, first)
    assert meta["tried"][1]["detail"] == "refused by treg: insufficient_balance"
    assert await _settled(r.headers["X-Treg-Call-Id"]) == {":r0": meta["charged_micro"]}
    assert [h.endpoint_id for h in await _holds()] == ["elsewhere"]


@KEPT
async def test_a_later_childs_own_4xx_refusal_returns_the_answer_already_paid_for(
    clients, providers, monkeypatch, job, body, headers, names, first,
):
    prefer = providers(*names)
    answer = _relay_by_provider({names[0]: [first]}, [])

    async def relay(request, upstream_url, *args, **kwargs):
        if names[0] not in upstream_url:
            raise ResolutionFailed("credential_missing", status_code=401, detail="no credential")
        return await answer(request, upstream_url, *args, **kwargs)

    monkeypatch.setattr(call_service, "relay", relay)
    before = await _balance(clients)
    r = await clients.post(f"/call/{job}", json=body, headers={**headers, **prefer})
    meta = _assert_kept(r, names, first)
    assert [t["outcome"] for t in meta["tried"]][1] == "error"
    assert before - await _balance(clients) == meta["charged_micro"] and await _holds() == []


GONE = (200, {"results": [], "errors": [{"url": PAGE["url"], "error": "page_not_found"}]})


async def test_a_later_not_found_returns_the_wall_page_already_paid_for(clients, providers, monkeypatch):
    prefer = providers("keenable", "tinyfish", "firecrawl")
    seen = []
    first = (200, {"content": WALL})
    monkeypatch.setattr(call_service, "relay", _relay_by_provider({"keenable": [first], "tinyfish": [GONE]}, seen))
    before = await _balance(clients)
    r = await clients.post(f"/call/{EXTRACT}", json=PAGE, headers=prefer)
    meta = _assert_kept(r, ("keenable",), first)
    assert [s[0] for s in seen] == ["keenable", "tinyfish"], "the target is gone: nobody else is asked"
    assert [t["outcome"] for t in meta["tried"]] == ["weak", "not_found"] and meta["outcome"] == "weak"
    assert before - await _balance(clients) == meta["charged_micro"] and await _holds() == []


async def test_a_not_found_after_an_uncharged_wall_page_is_still_a_free_404(clients, providers, monkeypatch):
    prefer = providers("linkup", "tinyfish")
    monkeypatch.setattr(call_service, "relay", _relay_by_provider(
        {"linkup": [(200, {"markdown": WALL})], "tinyfish": [GONE]}, []))
    before = await _balance(clients)
    r = await clients.post(f"/call/{EXTRACT}", json=PAGE, headers=prefer)
    assert (r.status_code, r.json()["detail"]["error"]) == (404, "route_not_found"), r.text
    assert await _balance(clients) == before


BILLED_GONE = (200, {"output": {"data": {"statusCode": 404, "markdown": ""}}, "costUsd": 0.0009})


async def test_a_billed_not_found_after_an_uncharged_wall_page_is_a_free_404(clients, providers, monkeypatch):
    prefer = providers("linkup", "anyapi")
    monkeypatch.setattr(call_service, "relay", _relay_by_provider(
        {"linkup": [(200, {"markdown": WALL})], "anyapi": [BILLED_GONE]}, []))
    before = await _balance(clients)
    r = await clients.post(f"/call/{EXTRACT}", json=PAGE, headers=prefer)
    assert (r.status_code, r.json()["detail"]["error"]) == (404, "route_not_found"), r.text
    assert r.json()["detail"]["released_micro"] > 0, "the provider did bill this not-found"
    assert await _balance(clients) == before and await _holds() == []


async def test_a_billed_not_found_adds_nothing_to_the_answer_already_paid_for(clients, providers, monkeypatch):
    prefer = providers("keenable", "anyapi")
    first = (200, {"content": WALL})
    monkeypatch.setattr(call_service, "relay", _relay_by_provider({"keenable": [first], "anyapi": [BILLED_GONE]}, []))
    before = await _balance(clients)
    r = await clients.post(f"/call/{EXTRACT}", json=PAGE, headers=prefer)
    meta = _assert_kept(r, ("keenable",), first)
    assert [(t["outcome"], t["charged_micro"] > 0) for t in meta["tried"]] == [("weak", True), ("not_found", False)]
    assert meta["charged_micro"] == meta["tried"][0]["charged_micro"] == before - await _balance(clients)
    call_id = r.headers["X-Treg-Call-Id"]
    assert await _settled(call_id) == {":r0": meta["charged_micro"]} and await _holds() == []
    async with session_maker() as db:
        closes = [e.kind for e in (await db.execute(select(LedgerEntry).where(
            LedgerEntry.call_id == f"{call_id}:r1", LedgerEntry.kind != "reserve"))).scalars()]
    assert closes == ["release"]


async def test_a_pending_202_marks_a_kept_answer_at_another_domain(clients, providers, monkeypatch):
    prefer = providers("tomba", "enrow")
    monkeypatch.setattr(call_route, "ROUTED_ASYNC_WAIT_SECONDS", 0.01)
    monkeypatch.setattr(call_service, "relay", _relay_by_provider(
        {"tomba": [TOMBA_OFF], "enrow": [(200, {"id": "job-1"})]}, []))
    r = await clients.post(f"/call/{FIND}", json=ASK, headers={**STRICT_DOMAIN, **prefer})
    assert r.status_code == 202, r.text
    kept = r.json()["_treg"]["kept"]
    assert (kept["provider"], kept["outcome"], kept["domain_match"]) == ("tomba", "weak", False)
    assert kept["detail"] == "email at another domain than the one asked"


async def test_a_pending_202_carries_the_answer_already_paid_for(clients, providers, monkeypatch):
    prefer = providers("tomba", "bounceban")
    monkeypatch.setattr(call_route, "ROUTED_ASYNC_WAIT_SECONDS", 0.01)
    first = _word("accept_all")
    monkeypatch.setattr(call_service, "relay", _relay_by_provider(
        {"tomba": [first], "bounceban": [(200, VERIFYING)]}, []))
    before = await _balance(clients)
    r = await clients.post(f"/call/{VERIFY}", json={"email": "patrick@stripe.com"},
                           headers={**prefer, "X-Treg-Route-Decisive": "true"})
    assert r.status_code == 202, r.text
    meta = r.json()["_treg"]
    assert (meta["outcome"], meta["served_by"], meta["charged_micro"], meta["async"]["task_id"]) == (
        "pending", "bounceban.people.email.verify", None, "bb-1")
    kept = meta["kept"]
    assert (kept["served_by"], kept["provider"], kept["outcome"]) == ("tomba.people.email.verify", "tomba", "weak")
    assert kept["raw"] == first[1] and kept["output"]["status"] == "accept_all"
    assert kept["decision"] == {"decided": False, "decided_by": None, "ordered_by": "price"}
    paid = meta["tried"][0]["charged_micro"]
    assert paid > 0
    assert await _settled(r.headers["X-Treg-Call-Id"]) == {":r0": paid}
    async with session_maker() as db:
        task = (await db.execute(select(AsyncTaskRecord))).scalars().one()
    assert [h.id for h in await _holds()] == [task.call_id], "only the live task's hold stays open"
    assert before - await _balance(clients) == paid + meta["reserved_micro"]


async def test_a_pending_202_with_nothing_kept_is_unchanged(clients, providers, monkeypatch):
    prefer = providers("bounceban")
    monkeypatch.setattr(call_route, "ROUTED_ASYNC_WAIT_SECONDS", 0.01)
    monkeypatch.setattr(call_service, "relay", _relay_by_provider({"bounceban": [(200, VERIFYING)]}, []))
    r = await clients.post(f"/call/{VERIFY}", json={"email": "patrick@stripe.com"}, headers=prefer)
    assert r.status_code == 202 and "kept" not in r.json()["_treg"], r.text


async def test_every_account_out_is_a_capacity_503_not_a_cost_ceiling(clients, providers, monkeypatch):
    prefer = providers("leadmagic")
    monkeypatch.setattr(call_service, "relay", _relay_by_provider(
        {"leadmagic": [(402, {"error": "insufficient_credits"})]}, []))
    before = await _balance(clients)
    r = await clients.post(f"/call/{FIND}", json=ASK, headers=prefer)
    detail = r.json()["detail"]
    assert (r.status_code, detail["error"]) == (503, "provider_capacity_unavailable"), r.text
    assert int(r.headers["Retry-After"]) == detail["retry_after_s"] > 0
    assert [t["outcome"] for t in detail["tried"]] == ["skipped"] and detail["charged_micro"] == 0
    assert await _balance(clients) == before and await _holds() == []


async def test_every_allowance_used_up_is_the_quota_refusal_not_a_cost_ceiling(clients, providers, monkeypatch):
    prefer = providers("tomba", "hunter")
    _enable(monkeypatch, {"tomba.people.email.find": 0, "hunter.people.email.find": 0})
    monkeypatch.setattr(call_service, "relay", _relay({}, []))
    r = await clients.post(f"/call/{FIND}", json=ASK, headers=prefer)
    detail = r.json()["detail"]
    assert (r.status_code, detail["error"]) == (429, "org_endpoint_quota_exceeded"), r.text
    assert detail["endpoint_id"] == "tomba.people.email.find"
    assert [t["outcome"] for t in detail["tried"]] == ["skipped", "skipped"]


async def test_a_ceiling_that_kept_a_working_provider_out_is_still_route_max_cost(clients, providers, monkeypatch):
    prefer = providers("tomba", "hunter")
    _enable(monkeypatch, {"tomba.people.email.find": 0})
    monkeypatch.setattr(call_service, "relay", _relay({}, []))
    r = await clients.post(f"/call/{FIND}", json=ASK, headers={
        **prefer, "X-Treg-Route-Max-Cost": str(TOMBA_FIND_PRICE / 1_000_000)})
    assert (r.status_code, r.json()["detail"]["error"]) == (402, "route_max_cost"), r.text


@pytest.mark.parametrize("budget,asked", [(call_route.MAX_ERROR_FALLBACKS, ["enrow", "hunter"]), (0, ["enrow"])])
async def test_an_async_submission_without_a_task_moves_the_walk_on_uncharged(
    clients, providers, monkeypatch, budget, asked,
):
    prefer = providers("enrow", "hunter")
    monkeypatch.setattr(call_route, "MAX_ERROR_FALLBACKS", budget)
    seen = []
    monkeypatch.setattr(call_service, "relay", _relay_by_provider({
        "enrow": [(200, {"message": "try later", "credits_used": 1})],
        "hunter": [_hunter("patrick@stripe.com")]}, seen))
    before = await _balance(clients)
    r = await clients.post(f"/call/{FIND}", json=ASK, headers=prefer)
    assert [s[0] for s in seen] == asked
    spent = before - await _balance(clients)
    assert await _holds() == []
    if budget == 0:
        assert (r.status_code, r.json()["detail"]["error"], spent) == (502, "route_failed", 0)
        return
    assert r.status_code == 200, r.text
    meta = r.json()["_treg"]
    assert meta["served_by"] == "hunter.people.email.find" and meta["outcome"] == "hit"
    assert [(t["outcome"], t["charged_micro"] > 0) for t in meta["tried"]] == [("error", False), ("hit", True)]
    assert await _settled(r.headers["X-Treg-Call-Id"]) == {":r1": spent}
    assert spent == meta["charged_micro"] == int(r.headers["X-Treg-Cost-Micro"])


async def test_a_charge_reported_by_a_submission_without_a_task_is_released(clients, providers, monkeypatch):
    """A row may declare that its submission alone bills (`settle.usage.submission`)."""
    prefer = providers("enrow", "hunter")
    usage = catalog_store.load().by_id["enrow.people.email.find"]["settle"]["usage"]
    monkeypatch.setitem(usage, "submission", {"path": "response.billed", "value": "1"})
    seen = []
    monkeypatch.setattr(call_service, "relay", _relay_by_provider({
        "enrow": [(200, {"billed": "yes"})], "hunter": [_hunter("patrick@stripe.com")]}, seen))
    before = await _balance(clients)
    r = await clients.post(f"/call/{FIND}", json=ASK, headers=prefer)
    assert r.status_code == 200, r.text
    meta = r.json()["_treg"]
    assert [s[0] for s in seen] == ["enrow", "hunter"]
    assert [(t["outcome"], t["charged_micro"] > 0) for t in meta["tried"]] == [("error", False), ("hit", True)]
    assert await _settled(r.headers["X-Treg-Call-Id"]) == {":r1": meta["charged_micro"]}
    assert before - await _balance(clients) == meta["charged_micro"] and await _holds() == []


@pytest.mark.parametrize("sponsor", [{"endpoints": ["tomba.people.email.verify"], "call_max_micro": 1}], indirect=True)
async def test_a_skip_with_no_typed_refusal_keeps_the_402(free, verifiers_on, sponsor, monkeypatch):
    """No shipped skip gets here untyped today; a new one must not read as a provider failure."""
    monkeypatch.setattr(call_route, "_free_stop", lambda *_: {})
    monkeypatch.setattr(call_service, "relay", _relay({}, []))
    r = await free.post(f"/call/{VERIFY}", json={"email": "patrick@stripe.com"})
    assert (r.status_code, r.json()["detail"]["error"]) == (402, "route_max_cost"), r.text


async def test_a_finished_answer_keeps_its_marks_where_callers_found_them(clients, providers, monkeypatch):
    prefer = providers("tomba")
    monkeypatch.setattr(call_service, "relay", _relay_by_provider({"tomba": [TOMBA_OFF]}, []))
    r = await clients.post(f"/call/{FIND}", json=ASK, headers={**prefer, "X-Treg-Route-Confirm": "true"})
    assert r.status_code == 200, r.text
    keys = [k for k in r.json()["_treg"] if k in ("domain_match", "outcome", "charged_micro", "confirmation")]
    assert keys == ["domain_match", "outcome", "charged_micro", "confirmation"]


LONG_PAGE = {"url": "https://paper.example/article#:~:text=" + "%E4%B8%AD" * 4_500}


@pytest.fixture
def real_relay_to(monkeypatch):
    """The real relay in front of an upstream that answers every call it gets."""
    asked = []

    def handler(request: httpx.Request) -> httpx.Response:
        asked.append(request.url.host)
        answer = {"results": [{"url": LONG_PAGE["url"], "raw_content": "The article. " * 60}]}
        return httpx.Response(200, stream=httpx.ByteStream(json.dumps(answer).encode()))

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))

    async def relay(request, upstream_url, tool, secrets, _client, **kwargs):
        return await call_relay.relay(request, upstream_url, tool, secrets, client, **kwargs)

    monkeypatch.setattr(call_service, "relay", relay)
    return asked


async def test_a_provider_whose_url_would_be_too_long_is_skipped(clients, providers, real_relay_to):
    r = await clients.post(f"/call/{EXTRACT}", json=LONG_PAGE, headers=providers("keenable", "tavily"))
    assert r.status_code == 200, r.text
    assert [(t["provider"], t["outcome"]) for t in r.json()["_treg"]["tried"]] == [
        ("keenable", "skipped"), ("tavily", "hit")]
    assert len(real_relay_to) == 1 and await _holds() == []


async def test_a_url_too_long_for_every_provider_is_a_free_400(clients, providers, real_relay_to):
    before = await _balance(clients)
    r = await clients.post(f"/call/{EXTRACT}", json=LONG_PAGE, headers=providers("keenable"))
    assert r.status_code == 400 and "not valid" in r.text, r.text
    assert real_relay_to == [] and await _balance(clients) == before and await _holds() == []
