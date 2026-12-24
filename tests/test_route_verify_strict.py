"""`X-Treg-Route-Verify: strict`: a hit its check rejects is a miss, so the next provider is asked.

Every find and every check is billed at its own price; only a completed rejecting verdict moves the
call on, and a call where no hit passes is a miss."""

from __future__ import annotations

import asyncio

import pytest
from httpx import AsyncClient
from sqlmodel import select

from treg.application.call import idempotency, reserve
from treg.application.call import route as call_route
from treg.application.call import service as call_service
from treg.config import get_settings
from treg.domain.catalog import store as catalog_store
from treg.domain.catalog.routing import contracts as C
from treg.infra.db import session_maker
from treg.models import Hold, LedgerEntry

from test_marketplace_call import _balance, platform_on  # noqa: F401
from test_route_rules import envelope, published  # noqa: F401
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


@pytest.mark.parametrize("verdict", [BAD, _bb("risky", is_accept_all=True)])
async def test_true_keeps_the_strict_check_of_a_pro_call(
        clients: AsyncClient, verifiers_on, monkeypatch, published, verdict):
    """Older guides send `true` on every email find: on a Pro call it must not bring back an address
    the call would have looked past without the header."""
    await published(envelope(version=2, rules=[{
        "id": "q", "capability": "people.email.find", "match": {"input_type": "domain+full_name"},
        "order": ["tomba", "hunter"], "variant": "pro", "verify": "strict"}]))
    r, seen = await _ask(clients, monkeypatch, {"tomba": [TOMBA_HIT], "hunter": [HUNTER_HIT], "bounceban": [verdict, GOOD]},
                         **{"X-Treg-Route-Verify": "true"})
    assert seen == ["tomba", "bounceban", "hunter", "bounceban"] and r.headers["x-treg-route-variant"] == "pro"
    assert r.json()["output"]["email"] == "pc@stripe.com" and r.json()["_treg"]["verification"]["verdict"] == "valid"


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


def test_every_contracts_checks_name_real_words_and_sources():
    cat = catalog_store.load()
    for contract in cat.contracts.values():
        for check in filter(None, (contract.check, contract.check_name)):
            checker = cat.contracts[cat.by_id[check.endpoint]["capability"]]
            assert set(check.reject) <= set(checker.verdict_words), contract.capability
            assert set(check.accept) <= set(checker.verdict_words), contract.capability
            if check.name_from:
                source = cat.by_id[check.name_from]
                assert source["kind"] == "routed" and "full_name" in cat.contracts[source["capability"]].output, contract.capability


# ---- a route variant's rule with `verify: strict`: only an `accept` word passes --------------

PRO_RULE = {"id": "q", "capability": "people.email.find", "match": {"tld": "com"},
            "order": ["tomba", "hunter"], "variant": "pro", "verify": "strict"}


async def _ask_pro(clients, monkeypatch, answers):
    """A `:pro` call the published rule checks strictly; every hold is closed and the balance fell by the stated cost."""
    seen: list = []
    monkeypatch.setattr(call_service, "relay", _relay(answers, seen))
    before = await _balance(clients)
    r = await clients.post(f"/call/{FIND}:pro", json=ASK)
    assert r.status_code == 200, r.text
    assert r.headers["X-Treg-Route-Variant"] == "pro"
    assert before - await _balance(clients) == int(r.headers["X-Treg-Cost-Micro"]) == r.json()["_treg"]["charged_micro"]
    async with session_maker() as db:
        assert (await db.execute(select(Hold))).scalars().all() == []
    return r, seen


@pytest.mark.parametrize(("result", "flags", "word"), [("risky", {"is_accept_all": True}, "catch_all"),
                                                        ("risky", {}, "risky"), ("unknown", {}, "unknown")])
async def test_under_a_pro_rule_an_unsure_check_goes_on(clients: AsyncClient, verifiers_on, monkeypatch, published,
                                                       result, flags, word):
    await published(envelope(version=2, rules=[PRO_RULE]))
    r, seen = await _ask_pro(clients, monkeypatch, {"tomba": [TOMBA_HIT], "hunter": [HUNTER_HIT],
                                                    "bounceban": [_bb(result, **flags), GOOD]})
    d = r.json()
    assert seen == ["tomba", "bounceban", "hunter", "bounceban"]
    assert d["output"]["email"] == "pc@stripe.com" and d["_treg"]["verification"]["verdict"] == "valid"
    first, _ = d["_treg"]["tried"]
    assert first["outcome"] == "miss" and first["verification"]["verdict"] == word


async def test_under_a_pro_rule_no_deliverable_address_is_a_miss(clients: AsyncClient, verifiers_on, monkeypatch, published):
    await published(envelope(version=2, rules=[PRO_RULE]))
    unsure = _bb("risky", is_accept_all=True)
    r, _ = await _ask_pro(clients, monkeypatch, {"tomba": [TOMBA_HIT], "hunter": [HUNTER_HIT], "bounceban": [unsure, unsure]})
    d = r.json()
    assert d["_treg"]["outcome"] == "miss" and d["output"]["email"] is None and d["raw"] is None
    assert d["_treg"]["verification"]["verdict"] == "catch_all", "says why"


async def test_under_a_pro_rule_a_check_that_could_not_run_keeps_the_hit(clients: AsyncClient, verifiers_on, monkeypatch, published):
    await published(envelope(version=2, rules=[PRO_RULE]))
    down = (503, {"message": "down"})
    r, _ = await _ask_pro(clients, monkeypatch, {"tomba": [TOMBA_HIT], "bounceban": [down], "tomba-verify": [down],
                                                 "hunter-verify": [down]})
    assert r.json()["output"]["email"] == "patrick@stripe.com"
    assert r.json()["_treg"]["verification"]["reason"] == "checker_failed"


def test_accept_is_a_list_of_words_apart_from_reject():
    for check in ({"accept": "valid"}, {"reject": ["invalid"], "accept": ["valid", "invalid"]}):
        with pytest.raises(ValueError, match="accept"):
            C.parse_contracts({"contracts": {"x.find": {
                "identity": [{"email": "string"}], "output": {"email": {"type": "string"}},
                "check": {"endpoint": VERIFY, "field": "email", **check}}}})


def test_reject_is_a_list_of_words():
    with pytest.raises(ValueError, match="reject"):
        C.parse_contracts({"contracts": {"x.find": {
            "identity": [{"email": "string"}], "output": {"email": {"type": "string"}},
            "check": {"endpoint": VERIFY, "field": "email", "reject": "invalid"}}}})


async def test_cancelling_after_a_rejected_hit_charges_nothing(clients: AsyncClient, verifiers_on, monkeypatch):
    started, release = asyncio.Event(), asyncio.Event()
    monkeypatch.setattr(call_service, "relay", _relay(
        {"tomba": [TOMBA_HIT], "bounceban": [BAD], "hunter": [HUNTER_HIT]}, [], gate={"hunter": (started, release)}))
    before = await _balance(clients)
    task = asyncio.create_task(clients.post(f"/call/{FIND}", json=ASK, headers=STRICT))
    await asyncio.wait_for(started.wait(), 5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    async with session_maker() as db:
        assert (await db.execute(select(Hold))).scalars().all() == []
        assert not [e for e in (await db.execute(select(LedgerEntry))).scalars() if e.kind == "settle"]
    assert await _balance(clients) == before


async def test_a_running_checks_hold_is_not_spent_on_the_next_provider(clients: AsyncClient, verifiers_on, monkeypatch):
    """Off-domain and still being checked, the first hit sends the walk on. The ceiling fits the next
    find only if the running check's hold is spent twice."""
    off = (200, {"data": {"email": "p@other.example", "score": 99, "verification": {"status": "valid"}}})
    verifying = (200, {"id": "bb-1", "status": "verifying", "try_again_at": 1})
    monkeypatch.setattr(call_route, "ROUTED_ASYNC_WAIT_SECONDS", 0.05)

    async def ask(ceiling: int | None):
        seen: list = []
        # an endless poll supply; hunter's own hit is then checked by the same running verifier
        answers = {"tomba": [off], "bounceban": [verifying] * 40, "hunter": [HUNTER_HIT]}
        monkeypatch.setattr(call_service, "relay", _relay(answers, seen))
        before = await _balance(clients)
        r = await clients.post(f"/call/{FIND}", json=ASK, headers={
            **STRICT, "X-Treg-Route-Domain-Match": "strict",
            **({"X-Treg-Route-Max-Cost": f"{ceiling / 1e6:.6f}"} if ceiling else {})})
        assert r.status_code == 200, r.text
        return r.json()["_treg"], seen, before - await _balance(clients)

    meta, seen, _ = await ask(None)
    assert "hunter" in seen
    hold = meta["verification"]["cost_micro"]
    finds = sum(t["charged_micro"] for t in meta["tried"])
    assert hold > 0
    ceiling = finds + hold - 1
    meta, seen, taken = await ask(ceiling)
    assert "hunter" not in seen and meta["capped"] is True and taken <= ceiling
    assert meta["verification"]["pending"] is True


async def test_one_number_written_two_ways_is_checked_once(clients: AsyncClient, phone_on, monkeypatch):
    check = catalog_store.load().contracts["people.phone.find"].check
    assert call_route._check_key(check, {"phone": "+1 (415) 555-0142"}) == call_route._check_key(check, {"phone": "+14155550142"})
    national = call_route._check_key(check, {"phone": "(415) 555-0142"})
    assert national and national != call_route._check_key(check, {"phone": "+14155550142"}), "HLR needs the country code"


async def test_at_most_three_addresses_are_checked(clients: AsyncClient, verifiers_on, monkeypatch):
    """The walk ends with what passed, not with an unchecked address."""
    monkeypatch.setattr(call_route, "MAX_WEAK_FALLBACKS", 0)
    r, seen = await _ask(clients, monkeypatch, {"tomba": [TOMBA_HIT], "bounceban": [GOOD]}, **{"X-Treg-Route-Confirm": "true"})
    assert seen == ["tomba", "bounceban"] and r.json()["output"]["email"] == "patrick@stripe.com"
    assert r.json()["_treg"]["confirmation"]["confirmed"] is False


def test_a_later_check_is_a_routed_child_everywhere_a_ref_is_read():
    assert reserve._routed_chain("x:v2:r0")
    assert {f"x:v{n}:r0" for n in ("", 2, call_route.MAX_WEAK_FALLBACKS + 1)} <= set(idempotency._routed_child_ids("x"))
    assert not idempotency._speaks_for("x", "x:v2:r0")


@pytest.mark.parametrize(("suffix", "headers", "second", "upgraded", "verdict"), [
    ("", STRICT, BAD, False, "valid"),
    ("", STRICT, GOOD, True, "valid"),
    (":pro", {}, GOOD, True, "valid"),
    (":pro", {}, _bb("risky", is_accept_all=True), False, "valid"),
    (":pro", {}, _bb("risky"), False, "valid"),
    (":pro", {}, _bb("unknown"), False, "valid"),
    (":pro", STRICT, _bb("risky"), True, "risky"),
])
async def test_an_upgraded_address_is_checked_too(clients: AsyncClient, verifiers_on, monkeypatch, published,
                                                 suffix, headers, second, upgraded, verdict):
    if suffix:
        await published(envelope(version=2, rules=[{
            "id": "personal", "capability": "people.email.find.personal", "match": {"input_type": "linkedin_url"},
            "variant": "pro", "order": ["limadata"], "verify": "strict"}]))
    monkeypatch.setenv("TREG_PLATFORM_KEY_LIMADATA", "PLATFORM-LIMADATA-KEY")
    monkeypatch.setenv("TREG_PLATFORM_PROVIDERS", "limadata,bounceban")
    get_settings.cache_clear()
    inner = _relay({"bounceban": [GOOD, second],
                    "tomba": [(200, {"emails": ["first@gmail.com"]}), (200, {"emails": ["second@gmail.com"]})]}, [])

    async def relay(request, upstream_url, *a, **kw):
        return await inner(request, upstream_url if "bounceban" in upstream_url else "tomba", *a, **kw)
    monkeypatch.setattr(call_service, "relay", relay)
    r = await clients.post(f"/call/treg.people.email.find.personal{suffix}", json={"linkedin_url": "https://www.linkedin.com/in/x-y"},
                           headers={**headers, "X-Treg-Route-Upgrade": "email"})
    assert r.status_code == 200, r.text
    meta = r.json()["_treg"]
    assert r.json()["output"]["email"] == ("second@gmail.com" if upgraded else "first@gmail.com")
    assert meta["verification"]["verdict"] == verdict
    assert meta["upgrade"]["upgraded"] is upgraded
    if not upgraded:
        assert meta["upgrade"]["reason"] == "check_rejected"


@pytest.mark.parametrize("suffix", ["", ":pro"])
async def test_an_upgraded_address_is_checked_once_when_its_own_lookup_has_a_pro_rule(
        clients: AsyncClient, verifiers_on, monkeypatch, published, suffix):
    """The upgrade's lookup by email matches a strict Pro rule too. It does not run that rule's check
    of its own: the find checks the new address once, and the balance falls by the stated cost."""
    await published(envelope(version=2, rules=[
        {"id": key, "capability": "people.email.find.personal", "match": {"input_type": key},
         "variant": "pro", "order": ["limadata"], "verify": "strict"} for key in ("linkedin_url", "email")]))
    monkeypatch.setenv("TREG_PLATFORM_KEY_LIMADATA", "PLATFORM-LIMADATA-KEY")
    monkeypatch.setenv("TREG_PLATFORM_PROVIDERS", "limadata,bounceban")
    get_settings.cache_clear()
    seen: list = []
    inner = _relay({"bounceban": [GOOD, GOOD],
                    "tomba": [(200, {"emails": ["first@gmail.com"]}), (200, {"emails": ["second@gmail.com"]})]}, seen)

    async def relay(request, upstream_url, *a, **kw):
        return await inner(request, upstream_url if "bounceban" in upstream_url else "tomba", *a, **kw)
    monkeypatch.setattr(call_service, "relay", relay)
    before = await _balance(clients)
    r = await clients.post(f"/call/treg.people.email.find.personal{suffix}",
                           json={"linkedin_url": "https://www.linkedin.com/in/x-y"}, headers={"X-Treg-Route-Upgrade": "email"})
    assert r.status_code == 200, r.text
    assert r.json()["output"]["email"] == "second@gmail.com"
    assert seen == ["tomba", "bounceban", "tomba", "bounceban"]
    assert before - await _balance(clients) == int(r.headers["X-Treg-Cost-Micro"]) == r.json()["_treg"]["charged_micro"]
    async with session_maker() as db:
        assert (await db.execute(select(Hold))).scalars().all() == []
