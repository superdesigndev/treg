"""`X-Treg-Route-Verify: strict`: a hit its check rejects is a miss, so the next provider is asked.

Every find and every check is billed at its own price; only a completed rejecting verdict moves the
call on, and a call where no hit passes is a miss."""

from __future__ import annotations

import pytest
from httpx import AsyncClient
from sqlmodel import select

from treg.application.call import route as call_route
from treg.application.call import service as call_service
from treg.domain.catalog import store as catalog_store
from treg.domain.catalog.routing import contracts as C
from treg.infra.db import session_maker
from treg.models import Hold, LedgerEntry

from test_marketplace_call import _balance, platform_on  # noqa: F401
from test_route_verify import ASK, FIND, TOMBA_FIND_PRICE, TOMBA_HIT, VERIFY, _bb, _relay, verifiers_on  # noqa: F401
from test_route_verify_phone import ASK as PHONE_ASK, FIND as PHONE_FIND, HLR, _hlr, _tomba, phone_on  # noqa: F401

STRICT = {"X-Treg-Route-Verify": "strict"}
BAD, GOOD = _bb("undeliverable"), _bb("deliverable")


def _hunter(email: str) -> tuple[int, dict]:
    return 200, {"data": {"email": email, "score": 90, "verification": {"status": "valid"}}}


HUNTER_HIT = _hunter("pc@stripe.com")
HUNTER_MISS = (200, {"data": {"email": None, "score": None}})


async def _ask(clients, monkeypatch, answers, **headers):
    """The answer, what upstream saw; every hold is closed and the balance fell by the stated cost."""
    seen: list = []
    monkeypatch.setattr(call_service, "relay", _relay(answers, seen))
    before = await _balance(clients)
    r = await clients.post(f"/call/{FIND}", json=ASK, headers={**STRICT, **headers})
    assert r.status_code == 200, r.text
    cost = int(r.headers["X-Treg-Cost-Micro"])
    assert before - await _balance(clients) == cost == r.json()["_treg"]["charged_micro"]
    async with session_maker() as db:
        assert (await db.execute(select(Hold))).scalars().all() == []
    return r, seen


async def test_a_rejected_hit_goes_on_and_the_next_passing_one_is_returned(clients: AsyncClient, verifiers_on, monkeypatch):
    r, seen = await _ask(clients, monkeypatch, {"tomba": [TOMBA_HIT], "hunter": [HUNTER_HIT], "bounceban": [BAD, GOOD]})
    assert seen == ["tomba", "bounceban", "hunter", "bounceban"], "the winner is not checked twice"
    d = r.json()
    assert d["output"]["email"] == "pc@stripe.com" and d["_treg"]["served_by"] == "hunter.people.email.find"
    assert d["_treg"]["outcome"] == "hit" and d["_treg"]["verification"]["verdict"] == "valid"
    first, second = d["_treg"]["tried"]
    assert first["outcome"] == "miss" and first["verification"]["verdict"] == "invalid"
    assert second["outcome"] == "hit" and "verification" not in second
    assert d["_treg"]["charged_micro"] == (first["charged_micro"] + second["charged_micro"]
                                           + first["verification"]["cost_micro"] + d["_treg"]["verification"]["cost_micro"])
    call_id = r.headers["X-Treg-Call-Id"]
    async with session_maker() as db:
        settled = [e.call_id for e in (await db.execute(select(LedgerEntry))).scalars() if e.kind == "settle"]
    assert len(settled) == 4 and {f"{call_id}:v:r0", f"{call_id}:v2:r0"} < set(settled), "each child settles once"


async def test_a_first_hit_that_passes_costs_what_true_costs(clients: AsyncClient, verifiers_on, monkeypatch):
    r, seen = await _ask(clients, monkeypatch, {"tomba": [TOMBA_HIT], "bounceban": [GOOD]})
    v = r.json()["_treg"]["verification"]
    assert seen == ["tomba", "bounceban"] and v["verdict"] == "valid"
    assert r.json()["_treg"]["charged_micro"] == TOMBA_FIND_PRICE + v["cost_micro"]


async def test_no_passing_hit_is_a_miss(clients: AsyncClient, verifiers_on, monkeypatch):
    r, seen = await _ask(clients, monkeypatch, {"tomba": [TOMBA_HIT], "hunter": [HUNTER_MISS], "bounceban": [BAD]})
    d = r.json()
    assert seen == ["tomba", "bounceban", "hunter"]
    assert d["output"]["email"] is None and d["raw"] is None and d["_treg"]["served_by"] is None
    assert d["_treg"]["outcome"] == r.headers["X-Treg-Route-Outcome"] == "miss"
    assert d["_treg"]["verification"]["verdict"] == "invalid", "says why"


async def test_the_same_address_is_checked_once(clients: AsyncClient, verifiers_on, monkeypatch):
    r, seen = await _ask(clients, monkeypatch,
                         {"tomba": [TOMBA_HIT], "hunter": [_hunter("Patrick@Stripe.com")], "bounceban": [BAD]})
    assert seen == ["tomba", "bounceban", "hunter"] and r.json()["_treg"]["outcome"] == "miss"
    assert [("verification" in t) for t in r.json()["_treg"]["tried"]] == [True, False]


async def test_rejected_hits_are_bounded(clients: AsyncClient, verifiers_on, monkeypatch):
    monkeypatch.setattr(call_route, "MAX_WEAK_FALLBACKS", 0)
    r, seen = await _ask(clients, monkeypatch, {"tomba": [TOMBA_HIT], "bounceban": [BAD]})
    assert seen == ["tomba", "bounceban"] and r.json()["_treg"]["outcome"] == "miss"


@pytest.mark.parametrize(("result", "flags"), [("risky", {"is_accept_all": True}), ("risky", {}), ("unknown", {})])
async def test_an_unsure_check_keeps_the_hit(clients: AsyncClient, verifiers_on, monkeypatch, result, flags):
    r, seen = await _ask(clients, monkeypatch, {"tomba": [TOMBA_HIT], "bounceban": [_bb(result, **flags)]})
    assert seen == ["tomba", "bounceban"] and r.json()["output"]["email"] == "patrick@stripe.com"


async def test_a_failed_or_unaffordable_check_keeps_the_hit(clients: AsyncClient, verifiers_on, monkeypatch):
    down = (503, {"message": "down"})
    r, _ = await _ask(clients, monkeypatch, {"tomba": [TOMBA_HIT], "bounceban": [down], "tomba-verify": [down],
                                             "hunter-verify": [down]})
    assert r.json()["output"]["email"] == "patrick@stripe.com"
    assert r.json()["_treg"]["verification"]["reason"] == "checker_failed"
    r, seen = await _ask(clients, monkeypatch, {"tomba": [TOMBA_HIT]}, **{"X-Treg-Route-Max-Cost": "0.0095"})
    assert seen == ["tomba"] and r.json()["output"]["email"] == "patrick@stripe.com"
    assert r.json()["_treg"]["verification"]["reason"] == "over_cost_limit", "no second check is tried"


async def test_the_cost_ceiling_stops_the_walk_after_a_rejected_hit(clients: AsyncClient, verifiers_on, monkeypatch):
    r, seen = await _ask(clients, monkeypatch, {"tomba": [TOMBA_HIT], "bounceban": [BAD]}, **{"X-Treg-Route-Max-Cost": "0.014"})
    assert seen == ["tomba", "bounceban"]
    assert r.json()["_treg"]["outcome"] == "miss" and r.json()["_treg"]["capped"] is True


async def test_a_still_running_check_keeps_the_hit(clients: AsyncClient, verifiers_on, monkeypatch):
    verifying = (200, {"id": "bb-1", "status": "verifying", "try_again_at": 1})
    monkeypatch.setattr(call_service, "relay", _relay({"tomba": [TOMBA_HIT], "bounceban": [verifying] * 6}, []))
    monkeypatch.setattr(call_route, "ROUTED_ASYNC_WAIT_SECONDS", 0.05)
    r = await clients.post(f"/call/{FIND}", json=ASK, headers=STRICT)
    assert r.json()["output"]["email"] == "patrick@stripe.com" and r.json()["_treg"]["verification"]["pending"] is True


async def test_a_rejected_address_never_counts_for_confirm(clients: AsyncClient, verifiers_on, monkeypatch):
    r, _ = await _ask(clients, monkeypatch, {"tomba": [TOMBA_HIT], "hunter": [_hunter("patrick@stripe.com")],
                                             "bounceban": [BAD]}, **{"X-Treg-Route-Confirm": "true"})
    assert r.json()["_treg"]["outcome"] == "miss"


async def test_a_rejected_off_domain_hit_is_not_the_fallback(clients: AsyncClient, verifiers_on, monkeypatch):
    off = (200, {"data": {"email": "p@other.example", "score": 99, "verification": {"status": "valid"}}})
    r, _ = await _ask(clients, monkeypatch, {"tomba": [off], "hunter": [HUNTER_MISS], "bounceban": [BAD]},
                      **{"X-Treg-Route-Domain-Match": "strict"})
    assert r.json()["_treg"]["outcome"] == "miss"


async def test_a_dead_phone_is_a_miss(clients: AsyncClient, phone_on, monkeypatch):
    seen: list = []

    async def relay(request, upstream_url, tool, secrets, client, **kwargs):
        inner = _relay({"tomba": [_tomba("+14155550142")]} if "tomba" in upstream_url else {"hunter": [_hlr("DEAD")]}, seen)
        return await inner(request, upstream_url if "tomba" in upstream_url else "hunter", tool, secrets, client, **kwargs)
    monkeypatch.setattr(call_service, "relay", relay)
    before = await _balance(clients)
    r = await clients.post(f"/call/{PHONE_FIND}", json=PHONE_ASK, headers=STRICT)
    assert r.status_code == 200, r.text
    meta = r.json()["_treg"]
    assert meta["outcome"] == "miss" and meta["verification"]["verdict"] == "dead" and meta["verification"]["served_by"] == HLR
    assert r.json()["output"]["phone"] is None
    assert before - await _balance(clients) == meta["charged_micro"] == int(r.headers["X-Treg-Cost-Micro"])
    async with session_maker() as db:
        assert (await db.execute(select(Hold))).scalars().all() == []


@pytest.mark.parametrize(("endpoint", "body", "extra"), [
    (FIND, ASK, {"X-Treg-Route-Waterfall": "0"}), (VERIFY, {"email": "p@stripe.com"}, {})])
async def test_strict_is_refused_unbilled_where_it_cannot_work(clients: AsyncClient, verifiers_on, monkeypatch, endpoint, body, extra):
    seen: list = []
    monkeypatch.setattr(call_service, "relay", _relay({}, seen))
    before = await _balance(clients)
    r = await clients.post(f"/call/{endpoint}", json=body, headers={**STRICT, **extra})
    assert r.status_code == 422 and r.json()["detail"]["error"] == "route_verify_unsupported"
    assert seen == [] and await _balance(clients) == before


def test_reject_words_are_the_checkers_own():
    cat = catalog_store.load()
    for contract in cat.contracts.values():
        if contract.check and contract.check.reject:
            checker = cat.contracts[cat.by_id[contract.check.endpoint]["capability"]]
            assert set(contract.check.reject) <= set(checker.verdict_words), contract.capability


def test_reject_is_a_list_of_words():
    with pytest.raises(ValueError, match="reject"):
        C.parse_contracts({"contracts": {"x.find": {
            "identity": [{"email": "string"}], "output": {"email": {"type": "string"}},
            "check": {"endpoint": VERIFY, "field": "email", "reject": "invalid"}}}})
