"""Pools that open children only through a routed endpoint (`SponsorPool.routes`), and pools limited
to teams by their source (`SponsorPool.sources`, the first owner's `User.signup_source`)."""
from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from sqlmodel import select, update

from treg import policy
from treg.api import create_app
from treg.application.call import service as call_service
from treg.config import get_settings
from treg.infra.db import session_maker
from treg.models import User

from test_call_events import _flushed, events_on  # noqa: F401
from test_marketplace_call import platform_on  # noqa: F401
from test_route_verify import _relay, verifiers_on  # noqa: F401
from test_routing import _relay_by_provider
from test_sponsored_call import _nothing_recorded, _org_id, forwarding, free  # noqa: F401
from test_sponsored_routed import ADDRESS, HUNTER, TOMBA, VERIFY, _word

VIEW = {"X-Treg-View": "1"}
SOURCE = "last30days"


def _registry(*pools: policy.SponsorPool, balances: dict | None = None) -> tuple[policy.PolicyRegistry, dict]:
    state: dict = {"answer": policy.SponsorGrant(), "asked": [], "finished": []}

    async def admission(ctx):
        state["asked"].append(ctx)
        return state["answer"]

    async def finish(ctx, grant, outcome):
        state["finished"].append(outcome)

    async def balance(ctx):
        return balances or {}

    registry = policy.PolicyRegistry()
    registry.on_sponsor(pools=list(pools), admission=admission, finish=finish, balance=balance)
    return registry, state


@pytest.fixture
def pools(monkeypatch):
    """`pools(*pools, balances=...)` makes these the deployment's pools, forwarded to as treg.to does,
    and returns what admission was asked."""
    monkeypatch.setenv("TREG_SPONSORED_FORWARD_URL", "http://sponsored.internal")
    monkeypatch.setenv("TREG_SPONSORED_FORWARD_TOKEN", "forward-secret")
    get_settings.cache_clear()

    def install(*listed: policy.SponsorPool, balances: dict | None = None) -> dict:
        registry, state = _registry(*listed, balances=balances)
        monkeypatch.setattr(policy, "registry", registry)
        return state
    yield install
    get_settings.cache_clear()


async def _from(clients, source: str) -> None:
    email = (await clients.get("/auth/me")).json()["email"]
    async with session_maker() as db:
        await db.execute(update(User).where(User.email == email).values(signup_source=source))
        await db.commit()


def _route_pool(**kwargs) -> policy.SponsorPool:
    return policy.SponsorPool(id="routes", routes={VERIFY: [TOMBA]}, **kwargs)


async def test_a_route_pool_pays_for_its_children_only_through_the_route(
        clients, free, verifiers_on, pools, monkeypatch, events_on):
    state = pools(_route_pool())
    seen = []
    monkeypatch.setattr(call_service, "relay", _relay({"tomba-verify": [_word("valid")]}, seen))
    r = await free.post(f"/call/{VERIFY}", json=ADDRESS)
    assert r.status_code == 200, r.text
    assert seen == ["tomba-verify"] and r.headers["X-Treg-Cost-Micro"] == "0"
    [ctx] = state["asked"]
    assert (ctx.endpoint_id, ctx.sponsor_pool, ctx.route_id) == (TOMBA, "routes", VERIFY)
    child = next(e for e in await _flushed(events_on) if e["endpoint_id"] == TOMBA)
    assert child["input_meta"] == {**child["input_meta"], "funding": "sponsored", "sponsor_pool": "routes",
                                   "route_id": VERIFY}

    direct = await free.post(f"/call/{TOMBA}", json=ADDRESS)
    assert direct.status_code == 400, direct.text
    assert direct.headers["X-Treg-Error-Code"] == "sponsored_not_offered"
    assert len(state["asked"]) == 1 and seen == ["tomba-verify"]
    await _nothing_recorded(await _org_id(clients))


async def test_a_route_pool_routes_only_among_the_children_it_lists(clients, free, verifiers_on, pools, monkeypatch):
    state = pools(_route_pool())
    seen = []
    monkeypatch.setattr(call_service, "relay", _relay({"tomba-verify": [_word(None)]}, seen))
    r = await free.post(f"/call/{VERIFY}", json=ADDRESS)
    assert seen == ["tomba-verify"], f"{HUNTER} routes this job too, but the pool does not list it"
    assert [ctx.endpoint_id for ctx in state["asked"]] == [TOMBA]
    assert r.headers["X-Treg-Cost-Micro"] == "0"


async def test_a_pool_for_one_source_refuses_every_other_team(clients, free, verifiers_on, pools, monkeypatch):
    state = pools(_route_pool(sources=[SOURCE]))
    seen = []
    monkeypatch.setattr(call_service, "relay", _relay({}, seen))
    r = await free.post(f"/call/{VERIFY}", json=ADDRESS)
    assert r.status_code == 400, r.text
    assert r.headers["X-Treg-Error-Code"] == "sponsored_not_offered"
    assert seen == [] and state["asked"] == []


async def test_a_pool_for_one_source_serves_a_team_its_owner_signed_up_from(
        clients, free, verifiers_on, pools, monkeypatch):
    await _from(clients, SOURCE)
    state = pools(_route_pool(sources=[SOURCE]))
    seen = []
    monkeypatch.setattr(call_service, "relay", _relay({"tomba-verify": [_word("valid")]}, seen))
    r = await free.post(f"/call/{VERIFY}", json=ADDRESS)
    assert r.status_code == 200, r.text
    assert [(ctx.endpoint_id, ctx.sponsor_pool) for ctx in state["asked"]] == [(TOMBA, "routes")]


PEOPLE = "treg.people.search"
ZERO_PRICE, COUNTED = "quickenrich.people.search", "leadocean.people.search"


@pytest.fixture
def people_on(monkeypatch):
    for p in ("QUICKENRICH", "LEADOCEAN"):
        monkeypatch.setenv(f"TREG_PLATFORM_KEY_{p}", f"PLATFORM-{p}-KEY")
    monkeypatch.setenv("TREG_PLATFORM_PROVIDERS", "quickenrich,leadocean")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def _left(left: int, *, route: int | None = None, paused: bool = False) -> dict:
    routes = {} if route is None else {PEOPLE: policy.PoolBalance(left=route, limit=30)}
    until = datetime(2099, 1, 1, tzinfo=UTC) if paused else None
    return {"routes": policy.PoolBalance(left=left, limit=200, routes=routes, unavailable_until=until)}


@pytest.mark.parametrize("balances", [_left(0), _left(170, route=0), _left(170, route=9, paused=True)])
async def test_a_child_priced_at_zero_is_not_asked_once_the_teams_calls_are_used(
        clients, free, people_on, pools, monkeypatch, balances):
    state = pools(policy.SponsorPool(id="routes", routes={PEOPLE: [COUNTED]}), balances=balances)
    state["answer"] = policy.SponsorRefusal(status=429, message="No more until 00:00 UTC.", retry_after_s=600)
    seen: list = []
    monkeypatch.setattr(call_service, "relay", _relay_by_provider({"*": [(200, {})] * 3}, seen))
    r = await free.post(f"/call/{PEOPLE}", json={"title": "CTO"})
    assert r.status_code == 429, r.text
    assert r.headers["X-Treg-Error-Code"] == "sponsored_refused" and r.headers["Retry-After"] == "600"
    assert r.json()["detail"]["message"] == "No more until 00:00 UTC."
    assert seen == []


@pytest.mark.parametrize("balances", [_left(170, route=9), {}])
async def test_a_child_priced_at_zero_is_asked_while_calls_are_left_or_not_known(
        clients, free, people_on, pools, monkeypatch, balances):
    pools(policy.SponsorPool(id="routes", routes={PEOPLE: [COUNTED]}), balances=balances)
    seen: list = []
    monkeypatch.setattr(call_service, "relay", _relay_by_provider({"*": [(200, {})] * 3}, seen))
    r = await free.post(f"/call/{PEOPLE}", json={"title": "CTO"})
    assert r.status_code == 200, r.text
    assert [t["endpoint_id"] for t in r.json()["_treg"]["tried"]] == [ZERO_PRICE, COUNTED]
    assert len(seen) == 2


@pytest.mark.parametrize(("balances", "status"), [(_left(0), 429), (_left(1), 200), ({}, 200)])
async def test_team_limit_keeps_the_balance_check_for_a_later_zero_price_child(
        free, people_on, pools, monkeypatch, balances, status):
    state = pools(policy.SponsorPool(id="routes", routes={PEOPLE: [COUNTED]}), balances=balances)
    state["answer"] = policy.SponsorRefusal(429, "Try later.", scope="team")
    seen = []
    monkeypatch.setattr(call_service, "relay", _relay_by_provider({"*": [(200, {})]}, seen))
    r = await free.post(f"/call/{PEOPLE}", json={"title": "CTO"}, headers={"X-Treg-Route-Prefer": "leadocean"})
    assert r.status_code == status, r.text
    assert len(seen) == (1 if status == 200 else 0)
    if status == 200:
        assert [t["endpoint_id"] for t in r.json()["_treg"]["tried"]] == [COUNTED, ZERO_PRICE]


async def _offer(clients, endpoint_id: str, headers: dict | None = None) -> dict | None:
    r = await clients.get(f"/catalog/endpoints/{endpoint_id}", headers={**VIEW, **(headers or {})})
    assert r.status_code == 200, r.text
    return r.json()["data"]["endpoint"].get("daily_free")


BALANCES = {"routes": policy.PoolBalance(left=90, limit=100, routes={VERIFY: policy.PoolBalance(left=12, limit=30)})}


async def test_the_catalog_offers_a_route_pool_on_the_routed_row_to_its_teams(clients, pools):
    await _from(clients, SOURCE)
    pools(_route_pool(sources=[SOURCE]), balances=BALANCES)
    routed = await _offer(clients, VERIFY)
    assert (routed["left"], routed["limit"]) == (12, 30), "the narrower of the pool and the route"
    assert routed["call_template"].startswith(f"treg call {VERIFY}:free ")
    assert await _offer(clients, TOMBA) is None, "the child is sponsored only through the route"
    assert await _offer(clients, VERIFY, {"X-Treg-Token": ""}) is None, "a caller not known has no source"


async def test_the_catalog_offers_a_pool_for_one_source_to_no_other_team(clients, pools):
    pools(_route_pool(sources=[SOURCE]), balances=BALANCES)
    assert await _offer(clients, VERIFY) is None


def _capped(used: dict[str, int], left: int = 90) -> dict:
    return {"direct": policy.PoolBalance(left=left, limit=100, endpoint_limit=30, endpoint_used=used)}


@pytest.mark.parametrize(("used", "left", "shown"), [
    ({TOMBA: 12}, 90, (18, 30)), ({}, 90, (30, 30)), ({TOMBA: 31}, 90, (0, 30)), ({TOMBA: 1}, 5, (5, 30))])
async def test_the_catalog_shows_what_is_left_of_an_endpoints_own_cap(clients, pools, used, left, shown):
    pools(policy.SponsorPool(id="direct", endpoints=[TOMBA]), balances=_capped(used, left))
    offer = await _offer(clients, TOMBA)
    assert (offer["left"], offer["limit"]) == shown
    assert ("call_template" in offer) is (shown[0] > 0)


async def test_an_endpoint_cap_does_not_narrow_the_routed_row_over_it(clients, pools):
    pools(policy.SponsorPool(id="direct", endpoints=[TOMBA]), balances=_capped({TOMBA: 30}))
    offer = await _offer(clients, VERIFY)
    assert (offer["left"], offer["limit"]) == (90, 100), "the route may still ask its other providers"


@pytest.mark.parametrize("cap", [
    {"endpoint_limit": 0}, {"endpoint_limit": True}, {"endpoint_limit": 30, "endpoint_used": {TOMBA: -1}},
    {"endpoint_limit": 30, "endpoint_used": {TOMBA: "1"}}, {"endpoint_limit": 30, "endpoint_used": [TOMBA]}])
async def test_a_malformed_endpoint_cap_shows_no_numbers(cap):
    registry, _ = _registry(policy.SponsorPool(id="direct", endpoints=[TOMBA]),
                            balances={"direct": policy.PoolBalance(left=1, limit=2, **cap)})
    ctx = policy.SponsorBalanceContext(org_id=1, user_id=1, caller_email="a@b.c", owner_email=None,
                                       org_has_paid=False, org_created_at=None, api_key_id=None)
    assert dict(await registry.sponsor_balance(ctx)) == {}


async def _platform_offer(clients, endpoint_id: str, headers: dict | None = None):
    r = await clients.get("/catalog/platforms/people", params={"include_hidden": 1}, headers=headers or {})
    assert r.status_code == 200, r.text
    row = next(e for cap in r.json()["capabilities"] for e in cap["endpoints"] if e["id"] == endpoint_id)
    return r, row.get("daily_free")


async def test_the_platform_page_offers_the_routed_row_its_numbers_to_the_team_alone(clients, pools):
    pools(_route_pool(), balances=BALANCES)
    r, routed = await _platform_offer(clients, VERIFY)
    assert (routed["left"], routed["limit"]) == (12, 30)
    assert routed["call_template"].startswith(f"treg call {VERIFY}:free ")
    assert r.headers["cache-control"] == "private, no-store"
    shown = [e for d in r.json()["domains"] for row in d["rows"] for e in row["endpoints"] if e["id"] == VERIFY]
    assert shown and all(e["daily_free"] == routed for e in shown), "the dashboard reads the ledger"
    assert (await _platform_offer(clients, TOMBA))[1] is None, "the child is sponsored only through the route"
    r, anonymous = await _platform_offer(clients, VERIFY, {"X-Treg-Token": ""})
    assert (anonymous["left"], anonymous["limit"]) == (None, None)
    assert anonymous["call_template"].startswith(f"treg call {VERIFY}:free ")
    assert "cache-control" not in r.headers, "the same for every reader, so a shared cache may keep it"


async def test_the_platform_page_offers_a_pool_for_one_source_to_no_other_team(clients, pools):
    pools(_route_pool(sources=[SOURCE]), balances=BALANCES)
    assert (await _platform_offer(clients, VERIFY))[1] is None


async def test_the_platform_page_offers_a_pool_for_one_source_to_its_teams_and_not_to_a_stranger(clients, pools):
    await _from(clients, SOURCE)
    pools(_route_pool(sources=[SOURCE]), balances=BALANCES)
    assert (await _platform_offer(clients, VERIFY))[1]["left"] == 12
    assert (await _platform_offer(clients, VERIFY, {"X-Treg-Token": ""}))[1] is None, "a caller not known has no source"


async def test_a_used_up_platform_row_has_no_free_line(clients, pools):
    pools(_route_pool(), balances={"routes": policy.PoolBalance(left=0, limit=100)})
    offer = (await _platform_offer(clients, VERIFY))[1]
    assert (offer["left"], offer["limit"]) == (0, 100) and "call_template" not in offer


async def test_a_paused_pool_with_a_narrower_route_has_no_free_line_on_the_platform(clients, pools):
    pools(_route_pool(), balances={"routes": policy.PoolBalance(
        90, 100, routes={VERIFY: policy.PoolBalance(12, 30)}, unavailable_until=datetime(2030, 1, 1, 15, tzinfo=UTC))})
    _, offer = await _platform_offer(clients, VERIFY)
    assert (offer["left"], offer["limit"]) == (12, 30)
    assert offer["unavailable_until"] == "2030-01-01T15:00:00Z" and "call_template" not in offer


def _installed(*listed: policy.SponsorPool):
    class Sponsoring:
        api_version = policy.POLICY_API_VERSION

        def install(self, app, registry):
            async def grant(ctx):
                return policy.SponsorGrant()

            async def done(ctx, grant, outcome):
                return None

            async def balance(ctx):
                return {}
            registry.on_sponsor(pools=list(listed), admission=grant, finish=done, balance=balance)
    return Sponsoring()


@pytest.fixture
def installs(monkeypatch):
    monkeypatch.setattr(policy, "registry", policy.registry)

    def install(*listed: policy.SponsorPool):
        point = SimpleNamespace(name="daily", load=lambda: _installed(*listed))
        monkeypatch.setattr(policy, "entry_points", lambda group: [point] if group == policy.ENTRY_POINT_GROUP else [])
    return install


def test_treg_does_not_start_when_a_route_lists_what_it_does_not_route(installs):
    installs(policy.SponsorPool(id="routes", routes={VERIFY: [TOMBA, "serpapi.google.serp.organic"],
                                                     TOMBA: [HUNTER]}))
    with pytest.raises(RuntimeError, match="sponsored endpoints that cannot be opened") as refused:
        create_app("all")
    assert f"serpapi.google.serp.organic (not routed by {VERIFY})" in str(refused.value)
    assert f"{TOMBA} (not a routed endpoint)" in str(refused.value)
    assert str(refused.value).count(" (") == 2


def test_pools_may_not_share_a_route_or_list_it_empty():
    with pytest.raises(ValueError) as refused:
        _registry(policy.SponsorPool(id="a", routes={VERIFY: [TOMBA]}),
                  policy.SponsorPool(id="b", routes={VERIFY: [HUNTER], "treg.x": []}))
    assert f"route {VERIFY} is in pools 'a' and 'b'" in str(refused.value)
    assert "route treg.x in pool 'b' lists no children" in str(refused.value)


def test_source_pools_may_share_a_route_only_with_the_pool_for_every_team_or_other_sources():
    _registry(policy.SponsorPool(id="all", routes={VERIFY: [TOMBA]}),
              policy.SponsorPool(id="one", routes={VERIFY: [HUNTER]}, sources=[SOURCE]),
              policy.SponsorPool(id="two", routes={VERIFY: [HUNTER]}, sources=["other"]))
    with pytest.raises(ValueError, match=f"route {VERIFY} is in pools 'one' and 'two'"):
        _registry(policy.SponsorPool(id="one", routes={VERIFY: [TOMBA]}, sources=[SOURCE]),
                  policy.SponsorPool(id="two", routes={VERIFY: [HUNTER]}, sources=[SOURCE, "other"]))


async def test_a_teams_own_source_pool_pays_before_the_pool_for_every_team(
        clients, free, verifiers_on, pools, monkeypatch):
    state = pools(policy.SponsorPool(id="all", routes={VERIFY: [TOMBA]}),
                  policy.SponsorPool(id="one", routes={VERIFY: [TOMBA]}, sources=[SOURCE]))
    assert policy.registry.sponsor_pool_for(TOMBA, source="", route=VERIFY).id == "all"
    await _from(clients, SOURCE)
    monkeypatch.setattr(call_service, "relay", _relay({"tomba-verify": [_word("valid")]}, []))
    assert (await free.post(f"/call/{VERIFY}", json=ADDRESS)).status_code == 200
    assert [ctx.sponsor_pool for ctx in state["asked"]] == ["one"]


async def test_a_balance_for_a_route_its_pool_does_not_open_shows_no_numbers():
    registry, _ = _registry(_route_pool(), balances={"routes": policy.PoolBalance(
        left=1, limit=2, routes={"treg.other": policy.PoolBalance(left=1, limit=1)})})
    ctx = policy.SponsorBalanceContext(org_id=1, user_id=1, caller_email="a@b.c", owner_email=None,
                                       org_has_paid=False, org_created_at=None, api_key_id=None)
    assert dict(await registry.sponsor_balance(ctx)) == {}


async def test_a_closed_child_leaves_its_route_and_the_route_keeps_its_balance():
    registry, _ = _registry(policy.SponsorPool(id="routes", routes={VERIFY: [TOMBA, HUNTER], "treg.x": [TOMBA]}),
                            balances={"routes": policy.PoolBalance(left=1, limit=2, routes={
                                "treg.x": policy.PoolBalance(left=1, limit=1)})})
    registry.close_sponsored_endpoints([TOMBA])
    [pool] = registry.sponsor_pools
    assert dict(pool.routes) == {VERIFY: frozenset({HUNTER}), "treg.x": frozenset()}
    assert registry.sponsor_pool_for(TOMBA, source="", route=VERIFY) is None
    assert registry.sponsor_pool_for(HUNTER, source="", route=VERIFY) is pool
    assert registry.sponsor_pool_for(HUNTER, source="") is None
    ctx = policy.SponsorBalanceContext(org_id=1, user_id=1, caller_email="a@b.c", owner_email=None,
                                       org_has_paid=False, org_created_at=None, api_key_id=None)
    assert dict(await registry.sponsor_balance(ctx)) != {}, "a route with every child closed is still the pool's"


async def test_the_owner_source_reaches_the_sponsored_call(clients):
    from treg.application.call import admission
    await _from(clients, SOURCE)
    async with session_maker() as db:
        facts = await admission._read_team_facts(db, await _org_id(clients))
        owner = (await db.execute(select(User).where(User.email == facts.owner_email))).scalar_one()
    assert facts.owner_source == SOURCE == owner.signup_source
