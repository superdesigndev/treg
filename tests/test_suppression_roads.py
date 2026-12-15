"""Enforce mode on the roads that wrap a provider's answer: overflow, routed calls, the route-verify
check, hub runs and the `/mcp/` call result. Every person is made up."""
from __future__ import annotations

import json

import pytest
from conftest import funded_user
from sqlmodel import select

from treg.application.call import overflow as O
from treg.application.call import service as call_service
from treg.application.call import suppression, suppression_answer, suppression_paid
from treg.application.call.types import UpstreamResponse
from treg.config import get_settings
from treg.domain.catalog import store as catalog_store
from treg.infra.db import session_maker
from treg.models import Hold, HubRun, HubTool, LedgerEntry, OverflowSpend

from test_capacity_overflow import _exhausted, _orthogonal, _route, _rows
from test_marketplace_call import EP, EP_CALL, EP_CALL_MICRO, EP_MICRO, _balance, _fake_relay, platform_on  # noqa: F401
from test_mcp import _call_tool, mcp_session
from test_route_verify import _bb, _relay, verifiers_on  # noqa: F401
from test_suppression_answer import JANE, ONE_PERSON, PEOPLE, WITHOUT_JANE
from test_suppression_call import _block, suppression_on  # noqa: F401
from test_suppression_rehearse import CALL, people_tool  # noqa: F401

FIND = "treg.people.email.find"
ASK = {"full_name": "Jane Roe", "domain": "example.com"}
FOUND = "jane.roe@example.com"
TOMBA_HIT = (200, {"data": {"email": FOUND, "score": 99, "verification": {"status": "valid"}}})


@pytest.fixture
def enforce(monkeypatch, suppression_on):
    """Enforce mode with the switch on and its key set; `_block` lists and loads the list."""
    monkeypatch.setenv("TREG_SUPPRESSION_ANSWER_MODE", "enforce")
    get_settings.cache_clear()
    suppression_paid.reset()
    yield
    suppression_paid.reset()
    get_settings.cache_clear()


@pytest.fixture
def overflow_on(monkeypatch, enforce, platform_on):
    monkeypatch.setenv("TREG_OVERFLOW_MODE", "on")
    monkeypatch.setenv("TREG_OVERFLOW_KEY_ORTHOGONAL", "ORTH-KEY")
    get_settings.cache_clear()
    monkeypatch.setitem(catalog_store.load().by_id[EP], "people_data", True)
    yield
    get_settings.cache_clear()


async def _entries() -> list[tuple[str, str]]:
    """(kind, call id) of every reserve, settle and release, sorted."""
    async with session_maker() as db:
        return sorted((e.kind, e.call_id or "") for e in (await db.execute(select(LedgerEntry))).scalars()
                      if e.kind in ("reserve", "settle", "release"))


async def _holds() -> list:
    async with session_maker() as db:
        return (await db.execute(select(Hold))).scalars().all()


def _counted(relay, calls: list):
    async def counting(*a, **kw):
        calls.append(1)
        return await relay(*a, **kw)
    return counting


def _envelope(data) -> dict:
    return {"success": True, "data": data, "priceCents": 0.3, "requestId": "run_1",
            "billing": {"chargedPriceCents": 0.3}}


# --- overflow: the aggregator's answer is checked before the child settles ---

async def test_an_overflow_answer_loses_the_listed_persons_row_at_the_normal_price(clients, overflow_on, monkeypatch):
    await _block(*JANE)
    await _route(price_micro=3_000)
    monkeypatch.setattr(call_service, "relay", _fake_relay(402, b'{"detail":"Insufficient balance"}'))
    monkeypatch.setattr(O, "_send", _orthogonal([(200, _envelope(PEOPLE))], []))
    before = await _balance(clients)
    r = await clients.get(CALL)
    assert r.status_code == 200, r.text
    assert r.json() == WITHOUT_JANE
    assert r.headers["X-Treg-Opted-Out-Rows"] == "1"
    assert r.headers["X-Treg-Served-Via"] == "overflow:orthogonal" and r.headers["X-Treg-Cost-Micro"] == "3000"
    assert before - await _balance(clients) == 3_000
    parent = r.headers["X-Treg-Call-Id"]
    assert await _entries() == sorted([("reserve", parent), ("release", parent),
                                       ("reserve", f"{parent}:overflow"), ("settle", f"{parent}:overflow")])


async def test_a_withheld_overflow_answer_releases_the_child_and_records_the_spend_once(clients, overflow_on, monkeypatch):
    await _block(*JANE)
    await _route(price_micro=3_000)
    direct: list = []
    monkeypatch.setattr(call_service, "relay", _counted(_fake_relay(402, b'{"detail":"Insufficient balance"}'), direct))
    asked: list = []
    monkeypatch.setattr(O, "_send", _orthogonal([(200, _envelope(json.loads(ONE_PERSON)))], asked))
    before = await _balance(clients)
    r = await clients.get(CALL)
    assert r.status_code == 451, r.text
    assert r.json()["detail"]["error"] == "opted_out_answer"
    assert "jane" not in r.text.lower()
    assert await _balance(clients) == before and await _holds() == []
    parent = r.headers["X-Treg-Call-Id"]
    assert await _entries() == sorted([("reserve", parent), ("release", parent),
                                       ("reserve", f"{parent}:overflow"), ("release", f"{parent}:overflow")])
    (spend,) = await _rows(OverflowSpend)
    assert (spend.calls, spend.cost_micro) == (1, 3_000), "treg paid the aggregator: recorded once"
    # treg paid for it: the same question is answered 451 before any provider or aggregator
    again = await clients.get(CALL)
    assert again.status_code == 451 and len(direct) == 1 and len(asked) == 1


async def test_a_withheld_overflow_answer_after_a_billed_direct_attempt_says_it_stays_charged(
        clients, overflow_on, monkeypatch):
    # A per-call row bills a rejection the provider reports charging for; the trigger is forced
    # because no provider is known to bill an answer that also reads as treg's capacity failure.
    await _block(*JANE)
    monkeypatch.setitem(catalog_store.load().by_id[EP_CALL], "people_data", True)
    await _route(endpoint_id=EP_CALL, provider="scrapecreators", path="/v1/facebook/group")
    monkeypatch.setattr(call_service, "relay", _fake_relay(400, b'{"success":false,"credits_charged":1}'))
    monkeypatch.setattr(O, "_trigger", lambda *a: "burst")
    monkeypatch.setattr(O, "_send", _orthogonal([(200, _envelope(json.loads(ONE_PERSON)))], []))
    before = await _balance(clients)
    r = await clients.get(f"/call/{EP_CALL}", params={"group_id": "1"})
    assert r.status_code == 451, r.text
    message = r.json()["detail"]["message"]
    assert "and did not charge you" not in message and "stays charged" in message
    assert r.headers["X-Treg-Cost-Micro"] == str(before - await _balance(clients)) == str(EP_CALL_MICRO)


# --- routed: an answer withheld on any child ends the whole call ---

async def test_a_withheld_child_ends_the_routed_call_even_after_a_kept_answer(clients, enforce, verifiers_on, monkeypatch):
    await _block("email", "jane.alt@example.com")
    seen: list = []
    other = (200, {"data": {"email": "jane.alt@example.com", "score": 90, "verification": {"status": "valid"}}})
    monkeypatch.setattr(call_service, "relay", _relay({"tomba": [TOMBA_HIT], "hunter": [other]}, seen))
    before = await _balance(clients)
    r = await clients.post(f"/call/{FIND}", json=ASK, headers={"X-Treg-Route-Confirm": "true"})
    assert r.status_code == 451, r.text
    assert r.json()["detail"]["error"] == "opted_out_answer" and FOUND not in r.text
    assert seen == ["tomba", "hunter"], "no provider after the withheld one"
    assert await _balance(clients) == before and await _holds() == []
    ref = r.headers["X-Treg-Call-Id"]
    assert await _entries() == sorted([("reserve", f"{ref}:r0"), ("release", f"{ref}:r0"),
                                       ("reserve", f"{ref}:r1"), ("release", f"{ref}:r1")])


async def test_a_routed_answer_adds_up_the_rows_its_children_lost(clients, enforce, verifiers_on, monkeypatch):
    seen: list = []
    agree = (200, {"data": {"email": FOUND, "score": 90, "verification": {"status": "valid"}}})
    monkeypatch.setattr(call_service, "relay", _relay({"tomba": [TOMBA_HIT], "hunter": [agree]}, seen))
    cut = {"tomba": 2, "hunter": 1}

    async def check(endpoint, body, **kw):
        return suppression_answer.Checked(body, cut[endpoint["provider"]])

    monkeypatch.setattr(suppression_answer, "check_answer", check)
    await _block("email", "someone.else@example.com")
    r = await clients.post(f"/call/{FIND}", json=ASK, headers={"X-Treg-Route-Confirm": "true"})
    assert r.status_code == 200, r.text
    assert seen == ["tomba", "hunter"]
    assert r.headers["X-Treg-Opted-Out-Rows"] == "3"


async def _tomba_through_overflow(monkeypatch, asked: list) -> None:
    """treg's own tomba account is out, so the routed call's first child is served by overflow."""
    await _route(endpoint_id="tomba.people.email.find", provider="tomba", method="GET", path="/v1/email-finder")
    await _exhausted("tomba")
    monkeypatch.setattr(O, "_send", _orthogonal([(200, _envelope(TOMBA_HIT[1]))], asked))


async def test_a_routed_call_withheld_after_an_overflow_child_charges_nothing(
        clients, overflow_on, verifiers_on, monkeypatch):
    await _block("email", "jane.alt@example.com")
    asked, seen = [], []
    await _tomba_through_overflow(monkeypatch, asked)
    other = (200, {"data": {"email": "jane.alt@example.com", "score": 90, "verification": {"status": "valid"}}})
    monkeypatch.setattr(call_service, "relay", _relay({"hunter": [other]}, seen))
    before = await _balance(clients)
    r = await clients.post(f"/call/{FIND}", json=ASK, headers={"X-Treg-Route-Confirm": "true"})
    assert r.status_code == 451, r.text
    assert "did not charge you" in r.json()["detail"]["message"]
    assert len(asked) == 1 and seen == ["hunter"]
    assert await _balance(clients) == before and await _holds() == []
    ref = r.headers["X-Treg-Call-Id"]
    assert await _entries() == sorted([("reserve", f"{ref}:r0:overflow"), ("release", f"{ref}:r0:overflow"),
                                       ("reserve", f"{ref}:r1"), ("release", f"{ref}:r1")])
    (spend,) = await _rows(OverflowSpend)
    assert (spend.calls, spend.cost_micro) == (1, 3_000), "treg paid the aggregator: recorded once"


async def test_a_routed_call_answered_after_an_overflow_child_charges_it_once(
        clients, overflow_on, verifiers_on, monkeypatch):
    await _block("email", "someone.else@example.com")
    asked, seen = [], []
    await _tomba_through_overflow(monkeypatch, asked)
    agree = (200, {"data": {"email": FOUND, "score": 90, "verification": {"status": "valid"}}})
    monkeypatch.setattr(call_service, "relay", _relay({"hunter": [agree]}, seen))
    before = await _balance(clients)
    r = await clients.post(f"/call/{FIND}", json=ASK, headers={"X-Treg-Route-Confirm": "true"})
    assert r.status_code == 200, r.text
    ref = r.headers["X-Treg-Call-Id"]
    async with session_maker() as db:
        settled = {e.call_id: e for e in (await db.execute(select(LedgerEntry))).scalars() if e.kind == "settle"}
    child = settled[f"{ref}:r0:overflow"]
    assert child.meta["cost_source"] == "aggregator" and child.meta["served_via"] == "overflow:orthogonal"
    assert before - await _balance(clients) == r.json()["_treg"]["charged_micro"] > 3_000
    assert await _holds() == []
    assert [k for k in await _entries() if k[1] == f"{ref}:r0:overflow"] == [
        ("reserve", f"{ref}:r0:overflow"), ("settle", f"{ref}:r0:overflow")]
    (spend,) = await _rows(OverflowSpend)
    assert (spend.calls, spend.cost_micro) == (1, 3_000)


def test_an_unbilled_child_takes_its_overflow_hold_with_it():
    from treg.application.call.route import _unbill
    from treg.application.call.settle import DeferredSettle

    pending = [DeferredSettle(ref, True, 3_000, None, "", {}) for ref in ("c:r0", "c:r0:overflow", "c:r1")]
    assert _unbill(pending, "c:r0")
    assert [d.billable for d in pending] == [False, False, True]


# --- the route-verify check: refused for the list, it ends the find ---

@pytest.mark.parametrize("why", ["opted_out", "opted_out_answer"])
async def test_a_check_refused_for_the_list_ends_the_find_free(clients, enforce, verifiers_on, monkeypatch, why):
    if why == "opted_out":
        # The found address is listed but the find's own answer is let through, so the check's
        # request names the listed person.
        await _block("email", FOUND)
        real = suppression_answer.enforcing
        monkeypatch.setattr(suppression_answer, "enforcing",
                            lambda ep: real(ep) and (ep or {}).get("provider") != "tomba")
        answers = {"tomba": [TOMBA_HIT], "bounceban": []}
    else:
        await _block("email", "jane.alt@example.com")
        answers = {"tomba": [TOMBA_HIT],
                   "bounceban": [_bb("deliverable", email=FOUND, suggested_email="jane.alt@example.com")]}
    seen: list = []
    monkeypatch.setattr(call_service, "relay", _relay(answers, seen))
    before = await _balance(clients)
    r = await clients.post(f"/call/{FIND}", json=ASK, headers={"X-Treg-Route-Verify": "true"})
    assert r.status_code == 451, r.text
    assert r.json()["detail"]["error"] == "opted_out_answer" and FOUND not in r.text
    assert seen == (["tomba"] if why == "opted_out" else ["tomba", "bounceban"])
    assert await _balance(clients) == before and await _holds() == []
    ref = r.headers["X-Treg-Call-Id"]
    expected = [("reserve", f"{ref}:r0"), ("release", f"{ref}:r0")]
    if why == "opted_out_answer":
        expected += [("reserve", f"{ref}:v:r0"), ("release", f"{ref}:v:r0")]
    assert await _entries() == sorted(expected)


# --- hub runs ---

@pytest.fixture
def hub_people(monkeypatch, enforce, platform_on):
    monkeypatch.setenv("TREG_HUB_ENABLED", "1")
    get_settings.cache_clear()
    monkeypatch.setitem(catalog_store.load().by_id[EP], "people_data", True)
    yield
    get_settings.cache_clear()


def _by_question(answers: dict[str, bytes]):
    """A provider answering by `aweme_id`."""
    async def relay(request, upstream_url, tool, secrets, client, drop_params=None, force_identity=False,
                    before_outbound=None):
        if before_outbound is not None:
            await before_outbound()
        body = answers[dict(request.query_items)["aweme_id"]]

        async def stream():
            yield body

        async def close():
            return None
        return UpstreamResponse(200, ((b"content-type", b"application/json"),), stream(), close)
    return relay


async def _live(clients, manifest: dict, check: dict, script: str | None = None) -> str:
    body = {"manifest": manifest, "readme": "x", "check": check, **({"script": script} if script else {})}
    r = await clients.post("/hub/tools", json=body)
    assert r.status_code in (200, 201), r.text
    tool_id = r.json()["tool_id"]
    from sqlalchemy import update
    async with session_maker() as s:
        await s.execute(update(HubTool).where(HubTool.tool_id == tool_id).values(status="live"))
        await s.commit()
    return tool_id


async def _last_run() -> HubRun:
    async with session_maker() as s:
        return (await s.execute(select(HubRun).order_by(HubRun.started_at))).scalars().all()[-1]


async def _buyer(clients) -> tuple[dict, int]:
    hdr = {"X-Treg-Token": (await funded_user(clients, "buyer@example.org"))["token"]}
    return hdr, (await clients.get("/orgs", headers=hdr)).json()[0]["org_id"]


async def test_a_steps_run_stops_on_a_withheld_answer_and_earlier_steps_stay_charged(clients, hub_people, monkeypatch):
    await _block(*JANE)
    monkeypatch.setattr(call_service, "relay", _by_question({"1": b'{"data": "2"}', "2": b'{"data": []}'}))
    manifest = {"name": "two-looks", "summary": "Two looks.", "inputs": {"q": {"type": "string", "default": "1"}},
                "uses": [EP],
                "steps": [{"name": "a", "call": EP, "input": {"aweme_id": "1"}},
                          {"name": "b", "call": EP, "input": {"aweme_id": "$a.data"}}],
                "output": {"a": "$a.data", "b": "$b.data"}, "price_usd": 0.01}
    tool_id = await _live(clients, manifest, {"inputs": {}, "fields": ["a"]})
    monkeypatch.setattr(call_service, "relay", _by_question({"1": b'{"data": "2"}', "2": ONE_PERSON}))
    hdr, buyer = await _buyer(clients)
    before = (await clients.get(f"/orgs/{buyer}/balance", headers=hdr)).json()["balance_micro"]
    r = await clients.post(f"/call/{tool_id}", json={"q": "jane@example.com"}, headers=hdr)
    assert r.status_code == 451, r.text
    assert r.json()["detail"]["error"] == "opted_out_answer" and r.json()["detail"]["step"] == "b"
    after = (await clients.get(f"/orgs/{buyer}/balance", headers=hdr)).json()["balance_micro"]
    assert before - after == EP_MICRO, "the first step stays charged; the withheld one and the price do not"
    run = await _last_run()
    assert run.status == "stopped" and run.inputs == {} and run.output is None
    entries = [(k, ref.split(":", 1)[1]) for k, ref in await _entries() if ref.startswith(run.run_id)]
    assert sorted(entries) == sorted([("reserve", "price"), ("release", "price"), ("reserve", "s0"),
                                      ("settle", "s0"), ("reserve", "s1"), ("release", "s1")])


SCRIPT = ("export default async function run(ctx) {"
          "  const r = await ctx.call('" + EP + "', {query: {aweme_id: '1'}});"
          "  ctx.charge(0.01, 'one look');"
          "  return { rows: r.json.data, contact: ctx.inputs.who + '@' + 'example.com' };"
          "}")


async def test_a_scripts_output_is_checked_before_its_price_is_taken(clients, hub_people, monkeypatch):
    await _block(*JANE)
    monkeypatch.setattr(call_service, "relay", _by_question({"1": b'{"data": [1]}'}))
    manifest = {"name": "builds-one", "summary": "Builds an address.",
                "inputs": {"who": {"type": "string", "default": "omar"}},
                "uses": [EP], "script": "run.js", "output": {"fields": ["rows", "contact"]},
                "pricing": {"max_price_usd": 0.05}}
    tool_id = await _live(clients, manifest, {"inputs": {}, "fields": ["rows"]}, SCRIPT)
    hdr, buyer = await _buyer(clients)
    before = (await clients.get(f"/orgs/{buyer}/balance", headers=hdr)).json()["balance_micro"]
    r = await clients.post(f"/call/{tool_id}", json={"who": "jane"}, headers=hdr)
    assert r.status_code == 451, r.text
    assert r.json()["detail"]["error"] == "opted_out_answer" and "jane@" not in r.text
    after = (await clients.get(f"/orgs/{buyer}/balance", headers=hdr)).json()["balance_micro"]
    assert before - after == EP_MICRO, "the step stays charged, the price is not taken"
    run = await _last_run()
    assert run.status == "stopped" and run.inputs == {} and run.output is None and run.log == []
    assert "jane" not in json.dumps(run.error).lower()
    entries = [(k, ref.split(":", 1)[1]) for k, ref in await _entries() if ref.startswith(run.run_id)]
    assert sorted(entries) == sorted([("reserve", "price"), ("release", "price"), ("reserve", "s0"), ("settle", "s0")])
    ok = await clients.post(f"/call/{tool_id}", json={"who": "omar"}, headers=hdr)
    assert ok.status_code == 200, ok.text


# --- /mcp/ shows the removed-row count ---

async def test_the_mcp_call_result_says_how_many_rows_went(clients, enforce, people_tool):
    await _block(*JANE)
    token = clients.headers["X-Treg-Token"]
    async with mcp_session(clients) as c:
        out = await _call_tool(c, "call", {"endpoint_id": EP, "params": {"aweme_id": "7"}}, token=token)
    assert out.get("status") == 200, out
    assert out["opted_out_rows"] == 1 and out["body"] == WITHOUT_JANE
    assert suppression.trusted_list() is not None


async def test_an_upgrade_withheld_for_the_list_ends_the_call_and_charges_nothing(clients, enforce, monkeypatch):
    from test_route_quality_upgrade import EMAIL, ENRICH, HARVEST_FIRST, _named, _Reader
    from test_routing import _relay_by_provider

    from treg.application.call import route as call_route
    for p in ("BLITZAPI", "HARVESTAPI"):
        monkeypatch.setenv(f"TREG_PLATFORM_KEY_{p}", f"PLATFORM-{p}-KEY")
    monkeypatch.setenv("TREG_PLATFORM_PROVIDERS", "blitzapi,harvestapi")
    get_settings.cache_clear()
    await _block("email", "alex.alt@example.com")
    upgraded = _named("harvestapi.linkedin.user.profile", "Alex", "Example")
    upgraded["element"]["contactEmail"] = "alex.alt@example.com"
    seen: list = []
    monkeypatch.setattr(call_route, "_route_quality_reader", _Reader(HARVEST_FIRST))
    monkeypatch.setattr(call_service, "relay", _relay_by_provider({
        "blitz": [(200, _named("blitzapi.people.email.reverse", "Alex", "Example"))],
        "harvest": [(200, upgraded)]}, seen))
    before = await _balance(clients)
    r = await clients.post(ENRICH, json=EMAIL, headers={"X-Treg-Route-Upgrade": "linkedin_url"})
    assert r.status_code == 451, r.text
    assert r.json()["detail"]["error"] == "opted_out_answer"
    assert [s[0] for s in seen] == ["blitz", "harvest"]
    assert await _balance(clients) == before and await _holds() == []
    ref = r.headers["X-Treg-Call-Id"]
    assert await _entries() == sorted([("reserve", f"{ref}:r0"), ("release", f"{ref}:r0"),
                                       ("reserve", f"{ref}:u:r1"), ("release", f"{ref}:u:r1")])


async def test_a_script_whose_output_check_times_out_does_not_count_against_the_maker(
        clients, hub_people, monkeypatch):
    from treg.application.hub import health

    await _block(*JANE)
    monkeypatch.setattr(call_service, "relay", _by_question({"1": b'{"data": [1]}'}))
    manifest = {"name": "builds-two", "summary": "Builds an address.",
                "inputs": {"who": {"type": "string", "default": "omar"}},
                "uses": [EP], "script": "run.js", "output": {"fields": ["rows", "contact"]},
                "pricing": {"max_price_usd": 0.05}}
    tool_id = await _live(clients, manifest, {"inputs": {}, "fields": ["rows"]}, SCRIPT)
    hdr, _ = await _buyer(clients)

    real = suppression_answer.check_answer

    async def slow(row, *a, **k):
        if row.get("id") == tool_id:
            raise suppression_answer._timed_out(False)
        return await real(row, *a, **k)

    monkeypatch.setattr(suppression_answer, "check_answer", slow)
    r = await clients.post(f"/call/{tool_id}", json={"who": "omar"}, headers=hdr)
    assert r.status_code == 503 and r.json()["detail"]["error"] == "suppression_answer_timeout", r.text
    run = await _last_run()
    assert run.status == "stopped"
    async with session_maker() as db:
        counted = (await db.execute(select(HubRun.run_id).where(
            HubRun.run_id == run.run_id, health.counts_as_run()))).scalars().all()
    assert counted == []
