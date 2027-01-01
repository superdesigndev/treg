"""Policy extension contract: loading, failure handling, and the signup_credit point end to end."""
import asyncio
import logging
import os
from collections import OrderedDict
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from sqlmodel import select

from conftest import verified_identity, verified_session, unproven_member
from treg import policy
from treg.bootstrap import create_app
from treg.config import get_settings
from treg.infra import kv
from treg.infra.db import session_maker
from treg.models import LedgerEntry, SignupPromoClaim, User

CTX = policy.SignupCreditContext(user_id=1, org_id=2, email="a.b+x@gmail.com", canonical_inbox="ab@gmail.com")


def _registry(handler) -> policy.PolicyRegistry:
    registry = policy.PolicyRegistry()
    registry.on_signup_credit(handler)
    return registry


async def test_no_handler_grants():
    assert await policy.PolicyRegistry().signup_credit(CTX) is policy.CreditDecision.GRANT


@pytest.mark.parametrize("decision", list(policy.CreditDecision))
async def test_handler_decides(decision):
    async def handler(ctx):
        assert ctx == CTX
        return decision
    assert await _registry(handler).signup_credit(CTX) is decision


@pytest.fixture
def faults(monkeypatch):
    monkeypatch.setattr(policy, "_failed_logged", {})
    seen = []
    monkeypatch.setattr(policy.analytics, "capture_fault", lambda **kw: seen.append(kw))
    return seen


def _assert_failed(caplog, faults, point, error, outcome, budget_ms):
    line, = [r.getMessage() for r in caplog.records if r.getMessage().startswith("event=policy_failed ")]
    assert f"point={point} error={error} outcome={outcome}" in line
    fields = dict(pair.split("=") for pair in line.split())
    assert float(fields["elapsed_ms"]) >= 0
    assert float(fields["budget_ms"]) == budget_ms
    assert faults == [{"component": f"policy.{point}.{error}", "fault_type": "PolicyFailed",
                       "value": f"{point} {error}"}]


async def test_failing_handler_falls_back_to_grant(caplog, faults):
    async def handler(ctx):
        raise ValueError("rule-name-123")
    with caplog.at_level(logging.WARNING, logger="treg"):
        assert await _registry(handler).signup_credit(CTX) is policy.CreditDecision.GRANT
    _assert_failed(caplog, faults, "signup_credit", "ValueError", "grant", policy.SIGNUP_CREDIT_BUDGET_S * 1000)
    assert "rule-name-123" not in caplog.text + repr(faults)  # an extension's message may name its rule


def test_one_handler_per_point():
    async def handler(ctx):
        return policy.CreditDecision.GRANT
    registry = _registry(handler)
    with pytest.raises(RuntimeError, match="already registered"):
        registry.on_signup_credit(handler)
    registry.on_call_admission(handler)
    with pytest.raises(RuntimeError, match="already registered"):
        registry.on_call_admission(handler)


CALL = policy.CallAdmissionContext(
    org_id=2, user_id=1, caller_email="w@agents.treg.local", owner_email="a@gmail.com",
    org_has_paid=False, org_created_at=None, api_key_id=None, endpoint_id="p.video-gen.x",
    provider="p", platform="video-gen", funding="platform", estimate_micro=100_000,
)


def _call_registry(handler) -> policy.PolicyRegistry:
    registry = policy.PolicyRegistry()
    registry.on_call_admission(handler)
    return registry


async def test_call_admission_allows_without_a_handler():
    registry = policy.PolicyRegistry()
    assert registry.asks_call_admission is False
    assert await registry.call_admission(CALL) is policy.CallDecision.ALLOW


@pytest.mark.parametrize("decision", list(policy.CallDecision))
async def test_call_admission_handler_decides(decision):
    async def handler(ctx):
        assert ctx == CALL
        return decision
    registry = _call_registry(handler)
    assert registry.asks_call_admission is True
    assert await registry.call_admission(CALL) is decision


async def _slow(ctx):
    await asyncio.sleep(1)
    return policy.CallDecision.DENY


async def _raises(ctx):
    raise ValueError("rule-name-123")


async def _answers_a_string(ctx):
    return "deny"


def _sync(ctx):
    return policy.CallDecision.DENY


@pytest.mark.parametrize(("handler", "error"), [
    (_slow, "TimeoutError"), (_raises, "ValueError"), (_answers_a_string, "BadOutcome"), (_sync, "TypeError"),
])
async def test_call_admission_failure_allows_and_is_reported(monkeypatch, caplog, faults, handler, error):
    monkeypatch.setattr(policy, "CALL_ADMISSION_BUDGET_S", 0.01)
    with caplog.at_level(logging.WARNING, logger="treg"):
        assert await _call_registry(handler).call_admission(CALL) is policy.CallDecision.ALLOW
    _assert_failed(caplog, faults, "call_admission", error, "allow", 10)
    assert "rule-name-123" not in caplog.text + repr(faults)


async def test_faults_roll_up_only_within_one_point_and_error(monkeypatch, posthog_events):
    monkeypatch.setattr(policy.analytics, "_fault_windows", OrderedDict())
    monkeypatch.setattr(policy, "_failed_logged", {})
    await _registry(_raises).signup_credit(CTX)
    for _ in range(3):
        await _call_registry(_raises).call_admission(CALL)
    await _call_registry(_sync).call_admission(CALL)

    events = await posthog_events("$exception")
    assert all(e["properties"]["$process_person_profile"] is False for e in events)
    assert sorted((p["component"], p["fault_occurrences"]) for p in (e["properties"] for e in events)) == [
        ("policy.call_admission.TypeError", 1),
        ("policy.call_admission.ValueError", 1),
        ("policy.call_admission.ValueError", 2),
        ("policy.signup_credit.ValueError", 1),
    ]


def _entry_points(monkeypatch, **extensions):
    points = [SimpleNamespace(name=name, load=lambda ext=ext: ext) for name, ext in extensions.items()]
    monkeypatch.setattr(policy, "entry_points",
                        lambda group: points if group == policy.ENTRY_POINT_GROUP else [])


class _Deferring:
    api_version = policy.POLICY_API_VERSION

    def __init__(self):
        self.app = None

    def install(self, app, registry):
        self.app = app

        async def handler(ctx):
            return policy.CreditDecision.DEFER
        registry.on_signup_credit(handler)


async def test_load_installs_extensions_into_a_fresh_registry(monkeypatch):
    monkeypatch.setattr(policy, "registry", policy.registry)
    extension = _Deferring()
    _entry_points(monkeypatch, guard=extension)
    app = object()
    assert policy.load_extensions(app, " guard ,") == ["guard"]
    assert extension.app is app
    assert await policy.registry.signup_credit(CTX) is policy.CreditDecision.DEFER
    _entry_points(monkeypatch)
    assert policy.load_extensions(app) == []
    assert await policy.registry.signup_credit(CTX) is policy.CreditDecision.GRANT


def test_load_refuses_another_api_version(monkeypatch):
    monkeypatch.setattr(policy, "registry", policy.registry)
    stale = _Deferring()
    stale.api_version = policy.POLICY_API_VERSION + 1
    _entry_points(monkeypatch, guard=stale)
    with pytest.raises(RuntimeError, match="targets policy API"):
        policy.load_extensions(object())


def test_create_app_refuses_a_missing_required_extension(monkeypatch):
    monkeypatch.setattr(policy, "registry", policy.registry)
    _entry_points(monkeypatch)
    monkeypatch.setenv("TREG_REQUIRED_EXTENSIONS", "guard")
    get_settings.cache_clear()
    try:
        with pytest.raises(RuntimeError, match="required extensions not installed: guard"):
            create_app("all")
        _entry_points(monkeypatch, guard=_Deferring())
        assert create_app("all").state.extensions == ["guard"]
    finally:
        get_settings.cache_clear()


async def _team(client, token, name):
    headers = token if isinstance(token, dict) else {"X-Treg-Token": token}
    r = await client.post("/orgs", json={"name": name}, headers=headers)
    assert r.status_code == 200, r.text
    return r.json()["org_id"]


async def _grants(org_id):
    async with session_maker() as db:
        return (await db.execute(select(LedgerEntry).where(
            LedgerEntry.org_id == org_id, LedgerEntry.kind == "grant"))).scalars().all()


async def test_deferred_credit_stays_claimable(clients, monkeypatch, caplog):
    seen = []
    decision = policy.CreditDecision.DEFER

    async def handler(ctx):
        seen.append(ctx)
        return decision
    monkeypatch.setattr(policy, "registry", _registry(handler))
    token = await verified_session(clients, "Farm.Er+one@GMail.com")

    with caplog.at_level(logging.INFO, logger="treg"):
        first = await _team(clients, token, "deferred")
    assert await _grants(first) == []
    assert "event=signup_credit_deferred" in caplog.text
    async with session_maker() as db:
        user = (await db.execute(select(User).where(User.email == "farm.er+one@gmail.com"))).scalar_one()
        assert user.signup_promo_available
        assert (await db.execute(select(SignupPromoClaim).where(
            SignupPromoClaim.user_id == user.id))).scalars().all() == []
    assert seen == [policy.SignupCreditContext(
        user_id=user.id, org_id=first, email="farm.er+one@gmail.com", canonical_inbox="farmer@gmail.com")]

    decision = policy.CreditDecision.GRANT
    second = await _team(clients, token, "granted")
    assert len(await _grants(second)) == 1
    # Once claimed, the point is never asked again for this user.
    await _team(clients, token, "third")
    assert len(seen) == 2


async def test_ineligible_users_never_reach_the_point(clients, monkeypatch):
    seen = []

    async def handler(ctx):
        seen.append(ctx)
        return policy.CreditDecision.GRANT
    monkeypatch.setattr(policy, "registry", _registry(handler))
    member = await unproven_member(clients, "legacy@example.org")
    await _team(clients, member["token"], "legacy-team")
    assert seen == []


async def test_failing_extension_grants_and_signup_succeeds(clients, monkeypatch, faults):
    async def handler(ctx):
        raise RuntimeError("down")
    monkeypatch.setattr(policy, "registry", _registry(handler))
    token = await verified_identity(clients, "down@example.org")
    assert len(await _grants(await _team(clients, token, "still-works"))) == 1
    assert [f["value"] for f in faults] == ["signup_credit RuntimeError"]


async def test_no_transaction_is_open_while_the_extension_decides(clients, monkeypatch):
    """The eligibility read's transaction is committed before the handler runs, so a slow
    extension never holds a database connection."""
    from treg.application import signup
    sessions, open_during_decision = [], []
    original = signup.signup_promo_email

    async def spy(db, user_id):
        sessions.append(db)
        return await original(db, user_id)

    async def handler(ctx):
        open_during_decision.append(sessions[-1].in_transaction())
        return policy.CreditDecision.GRANT
    monkeypatch.setattr(signup, "signup_promo_email", spy)
    monkeypatch.setattr(policy, "registry", _registry(handler))
    token = await verified_identity(clients, "pool@example.org")
    await _team(clients, token, "pool-team")
    assert open_during_decision == [False]


async def test_a_failing_point_logs_at_most_once_per_window(monkeypatch, caplog, faults):
    clock = [100.0]
    monkeypatch.setattr(policy, "_clock", lambda: clock[0])
    monkeypatch.setattr(policy, "CALL_ADMISSION_BUDGET_S", 0.02)

    async def stalled(ctx):
        clock[0] += 0.125
        raise TimeoutError
    registry = _call_registry(stalled)
    with caplog.at_level(logging.WARNING, logger="treg"):
        for _ in range(3):
            assert await registry.call_admission(CALL) is policy.CallDecision.ALLOW
        clock[0] += policy._FAILED_LOG_EVERY_S
        assert await registry.call_admission(CALL) is policy.CallDecision.ALLOW
    lines = [r.getMessage() for r in caplog.records if "event=policy_failed" in r.getMessage()]
    assert lines == [
        "event=policy_failed point=call_admission error=TimeoutError outcome=allow suppressed=0 elapsed_ms=125.0 budget_ms=20.0",
        "event=policy_failed point=call_admission error=TimeoutError outcome=allow suppressed=2 elapsed_ms=125.0 budget_ms=20.0",
    ]
    assert len(faults) == 4, "every failure still reaches the fault rollup"



@pytest.fixture
def local_store(monkeypatch):
    clock = [100.0]
    monkeypatch.setattr(kv.time, "monotonic", lambda: clock[0])
    store = kv.LocalStore()
    monkeypatch.setattr(kv, "store", lambda: store)
    return store, clock


async def test_count_use_counts_one_window_from_the_first_use(local_store):
    store, clock = local_store
    assert [await policy.count_use("origin-a", 60) for _ in range(3)] == [1, 2, 3]
    assert await policy.count_use("origin-b", 60) == 1
    clock[0] += 60
    assert await policy.count_use("origin-a", 60) == 1


async def test_count_use_keys_never_meet_treg_keys(local_store):
    store, _ = local_store
    assert await store.take("origin-a", 1, 60)
    assert await policy.count_use("origin-a", 60) == 1
    assert await store.take("origin-a", 1, 60) is False


async def test_count_use_is_none_when_the_store_cannot_answer(monkeypatch):
    store = kv.RedisStore("redis://127.0.0.1:1/0")
    monkeypatch.setattr(kv, "store", lambda: store)
    try:
        assert await policy.count_use("origin-a", 60) is None
        assert await store.take("origin-a", 5, 60) is False, "a budget nobody can read is spent"
    finally:
        await store.aclose()


@pytest.mark.skipif(not os.environ.get("TREG_TEST_KV_URL"), reason="set TREG_TEST_KV_URL to a scratch Redis")
async def test_count_use_on_a_real_store(monkeypatch, redis_stall_proof):
    store = kv.RedisStore(os.environ["TREG_TEST_KV_URL"])
    monkeypatch.setattr(kv, "store", lambda: store)
    key = f"test-{os.urandom(6).hex()}"
    try:
        assert sorted(await asyncio.gather(*(policy.count_use(key, 60) for _ in range(5)))) == [1, 2, 3, 4, 5]
        assert await policy.count_use(key, 60) == 6
        assert 0 < await store._client.ttl(f"policy:{key}") <= 60
    finally:
        await store._client.delete(f"policy:{key}")
        await store.aclose()


async def test_an_extension_can_defer_credit_past_a_shared_count(clients, monkeypatch, local_store):
    async def handler(ctx):
        uses = await policy.count_use("one-origin", 86_400)
        return policy.CreditDecision.DEFER if uses is not None and uses > 2 else policy.CreditDecision.GRANT
    monkeypatch.setattr(policy, "registry", _registry(handler))
    funded = []
    for name in ("first", "second", "third"):
        token = await verified_identity(clients, f"{name}@example.org")
        funded.append(len(await _grants(await _team(clients, token, name))))
    assert funded == [1, 1, 0]


SPONSORED = policy.CallAdmissionContext(
    org_id=2, user_id=1, caller_email="w@agents.treg.local", owner_email="a@gmail.com",
    org_has_paid=False, org_created_at=None, api_key_id=None, endpoint_id="p.search",
    provider="p", platform="search", funding="sponsored", estimate_micro=1_000,
    client_ip="203.0.113.7", client_asn="64500",
)
TEAM = policy.SponsorBalanceContext(
    org_id=2, user_id=1, caller_email="w@agents.treg.local", owner_email="a@gmail.com",
    org_has_paid=False, org_created_at=None, api_key_id=None,
)
HOUSE = policy.SponsorPool(id="house", endpoints=["p.search", "p.lookup"])
BRAND = policy.SponsorPool(id="brand", endpoints=("q.find",), label="Example Co")


async def _grant(ctx):
    return policy.SponsorGrant(handle=("held", ctx.endpoint_id))


async def _done(ctx, grant, outcome):
    return None


async def _balance(ctx):
    return {"house": policy.PoolBalance(left=221, limit=300)}


def _sponsor_registry(*, admission=_grant, finish=_done, balance=_balance, total=None) -> policy.PolicyRegistry:
    registry = policy.PolicyRegistry()
    registry.on_sponsor(pools=[HOUSE, BRAND], admission=admission, finish=finish, balance=balance, total=total)
    return registry


def test_the_paid_path_context_leaves_the_client_fields_empty():
    paid = policy.CallAdmissionContext(
        org_id=2, user_id=1, caller_email="a@gmail.com", owner_email=None, org_has_paid=True,
        org_created_at=None, api_key_id=None, endpoint_id="p.search", provider="p", platform="",
        funding="platform", estimate_micro=1_000)
    assert (paid.client_ip, paid.client_asn) == ("", "")


async def test_without_a_sponsor_nothing_is_sponsored_and_admission_refuses():
    registry = policy.PolicyRegistry()
    assert registry.offers_sponsored_calls is False
    assert registry.sponsor_pool_for("p.search", source="") is None
    assert registry.sponsor_pools == ()
    assert await registry.sponsor_admission(SPONSORED) == policy.SPONSOR_NOT_OFFERED
    assert policy.SPONSOR_NOT_OFFERED.status == 400
    assert await registry.sponsor_balance(TEAM) == {}
    await registry.sponsor_finish(SPONSORED, policy.SponsorGrant(), policy.SponsorOutcome.FAILED)


async def test_the_sponsor_points_get_the_call_context_and_the_handle_comes_back_unchanged():
    finished = []

    async def admission(ctx):
        assert ctx is SPONSORED
        assert isinstance(ctx, policy.CallAdmissionContext) and ctx.funding == "sponsored"
        return await _grant(ctx)

    async def finish(ctx, grant, outcome):
        finished.append((ctx, grant, outcome))
    registry = _sponsor_registry(admission=admission, finish=finish)
    assert registry.offers_sponsored_calls is True
    grant = await registry.sponsor_admission(SPONSORED)
    assert grant == policy.SponsorGrant(handle=("held", "p.search"))
    await registry.sponsor_finish(SPONSORED, grant, policy.SponsorOutcome.SERVED)
    assert finished == [(SPONSORED, grant, policy.SponsorOutcome.SERVED)]


@pytest.mark.parametrize("refusal", [
    policy.SponsorRefusal(429, "Today's free calls are used up.", retry_after_s=3600),
    policy.SponsorRefusal(400, "Not open for free calls."),
    policy.SponsorRefusal(403, "Add funds, then call without :free."),
    policy.SponsorRefusal(503, "Try later.", retry_after_s=0),
    policy.SponsorRefusal(429, "Try later.", reason="limit_reached"),
])
async def test_a_valid_refusal_reaches_the_caller_as_written(refusal):
    async def refuse(ctx):
        return refusal
    assert await _sponsor_registry(admission=refuse).sponsor_admission(SPONSORED) is refusal


def test_one_sponsor_per_registry():
    registry = _sponsor_registry()
    with pytest.raises(RuntimeError, match="already registered"):
        registry.on_sponsor(pools=[], admission=_raises, finish=_raises, balance=_raises)


async def _slow_grant(ctx):
    await asyncio.sleep(1)
    return policy.SponsorGrant()


async def _grants_a_decision(ctx):
    return policy.CallDecision.ALLOW


def _refusing(status, message="no", retry=None, reason=None):
    async def refuse(ctx):
        return policy.SponsorRefusal(status, message, retry, reason)
    return refuse


@pytest.mark.parametrize(("handler", "error"), [
    (_slow_grant, "TimeoutError"), (_raises, "ValueError"), (_grants_a_decision, "BadOutcome"),
    (_refusing(401), "BadOutcome"), (_refusing(429, " "), "BadOutcome"), (_refusing(429, retry=-1), "BadOutcome"),
    (_refusing(429, retry=True), "BadOutcome"), (_refusing(403, retry=60), "BadOutcome"), (_refusing(429, retry=1.5), "BadOutcome"),
    (_refusing(429, reason=" "), "BadOutcome"), (_refusing(429, reason=1), "BadOutcome"),
])
async def test_a_failing_admission_refuses_with_503_never_grants(monkeypatch, caplog, faults, handler, error):
    monkeypatch.setattr(policy, "SPONSOR_ADMISSION_BUDGET_S", 0.01)
    with caplog.at_level(logging.WARNING, logger="treg"):
        answer = await _sponsor_registry(admission=handler).sponsor_admission(SPONSORED)
    assert answer == policy.SPONSOR_UNAVAILABLE
    assert answer.status == 503
    _assert_failed(caplog, faults, "sponsor_admission", error, "unavailable", 10)
    assert "rule-name-123" not in caplog.text + repr(faults)


def test_each_sponsored_endpoint_is_in_exactly_the_pool_that_lists_it():
    listed = ["p.search", "p.lookup", "p.search"]
    house = policy.SponsorPool(id="house", endpoints=listed)
    listed.append("p.other")
    assert house.endpoints == {"p.search", "p.lookup"}
    registry = policy.PolicyRegistry()
    registry.on_sponsor(pools=iter([house, BRAND]), admission=_grant, finish=_done, balance=_balance)
    assert registry.sponsor_pools == (house, BRAND)
    assert registry.sponsor_pool_for("p.search", source="") is house
    assert registry.sponsor_pool_for("q.find", source="") is BRAND
    for near in ("p.other", "p.search:free", "P.search", "p.search ", "p", ""):
        assert registry.sponsor_pool_for(near, source="") is None


@pytest.mark.parametrize("endpoints", ["p.search", ["p.search", 7], [None]])
def test_a_pool_lists_its_endpoints_as_id_strings(endpoints):
    with pytest.raises(TypeError):
        policy.SponsorPool(id="house", endpoints=endpoints)


@pytest.mark.parametrize("pools", ["house", [HOUSE, {"id": "brand"}]])
def test_pools_must_be_sponsor_pools(pools):
    registry = policy.PolicyRegistry()
    with pytest.raises(TypeError):
        registry.on_sponsor(pools=pools, admission=_grant, finish=_done, balance=_balance)
    assert registry.offers_sponsored_calls is False


def test_pools_that_contradict_themselves_are_refused_naming_every_problem():
    registry = policy.PolicyRegistry()
    with pytest.raises(ValueError) as refused:
        registry.on_sponsor(pools=[
            HOUSE,
            policy.SponsorPool(id="house", endpoints=[]),
            policy.SponsorPool(id=" ", endpoints=[]),
            policy.SponsorPool(id="brand", endpoints=["p.lookup", "q.find"], label=""),
            policy.SponsorPool(id="other", endpoints=[], label=7),
        ], admission=_grant, finish=_done, balance=_balance)
    assert str(refused.value) == (
        "sponsor pools are invalid: pool id 'house' is used twice, pool id ' ' is empty or not a string, "
        "pool 'brand' has a label that is neither None nor a non-empty string, "
        "p.lookup is in pools 'house' and 'brand', "
        "pool 'other' has a label that is neither None nor a non-empty string")
    assert registry.offers_sponsored_calls is False


@pytest.mark.parametrize("pools", [[], [policy.SponsorPool(id="house", endpoints=[])]])
def test_no_pools_or_empty_pools_open_nothing(pools):
    registry = policy.PolicyRegistry()
    registry.on_sponsor(pools=pools, admission=_grant, finish=_done, balance=_balance)
    assert registry.offers_sponsored_calls is True
    assert registry.sponsor_pool_for("p.search", source="") is None


async def test_the_balance_reaches_treg_per_pool_and_read_only():
    async def balance(ctx):
        assert ctx is TEAM
        return {"house": policy.PoolBalance(0, 300), "brand": policy.PoolBalance(100, 100)}
    answer = await _sponsor_registry(balance=balance).sponsor_balance(TEAM)
    assert answer == {"house": policy.PoolBalance(0, 300), "brand": policy.PoolBalance(100, 100)}
    with pytest.raises(TypeError):
        answer["house"] = policy.PoolBalance(1, 1)
    assert await _sponsor_registry().sponsor_balance(TEAM) == {"house": policy.PoolBalance(221, 300)}


async def _slow_balance(ctx):
    await asyncio.sleep(1)
    return {}


def _balances(answer):
    async def balance(ctx):
        return answer
    return balance


@pytest.mark.parametrize("until", [None, datetime(2030, 1, 1, 15, tzinfo=UTC)])
async def test_balance_accepts_an_optional_aware_reset(until):
    answer = {"house": policy.PoolBalance(1, 2, unavailable_until=until)}
    assert await _sponsor_registry(balance=_balances(answer)).sponsor_balance(TEAM) == answer


@pytest.mark.parametrize("handler", [_slow_balance, _raises])
async def test_a_balance_that_raised_or_timed_out_rests_before_it_is_asked_again(monkeypatch, faults, handler):
    monkeypatch.setattr(policy, "SPONSOR_BALANCE_BUDGET_S", 0.01)
    now = [1000.0]
    monkeypatch.setattr(policy, "_clock", lambda: now[0])
    asked = []

    async def balance(ctx):
        asked.append(ctx)
        return await handler(ctx)
    registry = _sponsor_registry(balance=balance)
    assert await registry.sponsor_balance(TEAM) == {} and await registry.sponsor_balance(TEAM) == {}
    assert len(asked) == 1
    now[0] += policy.SPONSOR_BALANCE_REST_S
    await registry.sponsor_balance(TEAM)
    assert len(asked) == 2


async def test_a_slow_balance_keeps_its_answer_then_rests(monkeypatch, caplog, faults):
    now = [1000.0]
    monkeypatch.setattr(policy, "_clock", lambda: now[0])
    asked = []

    async def balance(ctx):
        asked.append(ctx)
        now[0] += 2 * policy.SPONSOR_BALANCE_SLOW_S
        return {"house": policy.PoolBalance(221, 300)}
    registry = _sponsor_registry(balance=balance)
    with caplog.at_level(logging.WARNING, logger="treg"):
        assert await registry.sponsor_balance(TEAM) == {"house": policy.PoolBalance(221, 300)}
    _assert_failed(caplog, faults, "sponsor_balance", "Slow", "rest", policy.SPONSOR_BALANCE_BUDGET_S * 1000)
    assert await registry.sponsor_balance(TEAM) == {} and len(asked) == 1
    now[0] += policy.SPONSOR_BALANCE_REST_S
    assert await registry.sponsor_balance(TEAM) == {"house": policy.PoolBalance(221, 300)}


async def test_an_invalid_balance_does_not_rest(faults):
    asked = []

    async def balance(ctx):
        asked.append(ctx)
        return {"house": policy.PoolBalance(3, 2)}
    registry = _sponsor_registry(balance=balance)
    await registry.sponsor_balance(TEAM)
    await registry.sponsor_balance(TEAM)
    assert len(asked) == 2


@pytest.mark.parametrize(("handler", "error"), [
    (_slow_balance, "TimeoutError"), (_raises, "ValueError"),
    (_balances([("house", policy.PoolBalance(1, 2))]), "BadOutcome"),
    (_balances({"gone": policy.PoolBalance(1, 2)}), "BadOutcome"),
    (_balances({"house": (1, 2)}), "BadOutcome"),
    (_balances({"house": policy.PoolBalance(3, 2)}), "BadOutcome"),
    (_balances({"house": policy.PoolBalance(-1, 2)}), "BadOutcome"),
    (_balances({"house": policy.PoolBalance(0, 0)}), "BadOutcome"),
    (_balances({"house": policy.PoolBalance(True, 2)}), "BadOutcome"),
    (_balances({"house": policy.PoolBalance(1, 2.0)}), "BadOutcome"),
    (_balances({"house": policy.PoolBalance(1, 2, unavailable_until=datetime(2030, 1, 1))}), "BadOutcome"),
    (_balances({"house": policy.PoolBalance(1, 2, unavailable_until="2030-01-01T15:00:00Z")}), "BadOutcome"),
    (_balances({"brand": policy.PoolBalance(1, 2), "house": policy.PoolBalance(5, 2)}), "BadOutcome"),
])
async def test_a_failing_balance_shows_no_numbers(monkeypatch, caplog, faults, handler, error):
    monkeypatch.setattr(policy, "SPONSOR_BALANCE_BUDGET_S", 0.01)
    with caplog.at_level(logging.WARNING, logger="treg"):
        assert await _sponsor_registry(balance=handler).sponsor_balance(TEAM) == {}
    _assert_failed(caplog, faults, "sponsor_balance", error, "empty", 10)
    assert "rule-name-123" not in caplog.text + repr(faults)


async def test_the_total_is_the_extensions_own_number_and_none_without_one():
    paused = policy.PoolBalance(312, 400, unavailable_until=datetime(2030, 1, 1, 15, tzinfo=UTC))
    assert await _sponsor_registry(total=_balances(paused)).sponsor_total(TEAM) == paused
    assert await _sponsor_registry(total=_balances(None)).sponsor_total(TEAM) is None
    assert await _sponsor_registry().sponsor_total(TEAM) is None
    assert await policy.PolicyRegistry().sponsor_total(TEAM) is None


@pytest.mark.parametrize(("handler", "error"), [
    (_slow_balance, "TimeoutError"), (_raises, "ValueError"),
    (_balances(policy.PoolBalance(3, 2)), "BadOutcome"), (_balances({"left": 1, "limit": 2}), "BadOutcome")])
async def test_a_failing_total_shows_no_number(monkeypatch, caplog, faults, handler, error):
    monkeypatch.setattr(policy, "SPONSOR_BALANCE_BUDGET_S", 0.01)
    with caplog.at_level(logging.WARNING, logger="treg"):
        assert await _sponsor_registry(total=handler).sponsor_total(TEAM) is None
    _assert_failed(caplog, faults, "sponsor_total", error, "empty", 10)


async def test_a_total_that_raised_rests_with_the_balance_and_both_return_after_it(monkeypatch, faults):
    now = [1000.0]
    monkeypatch.setattr(policy, "_clock", lambda: now[0])
    registry = _sponsor_registry(total=_raises)
    assert await registry.sponsor_total(TEAM) is None
    assert await registry.sponsor_balance(TEAM) == {}
    now[0] += policy.SPONSOR_BALANCE_REST_S
    assert await registry.sponsor_balance(TEAM) == {"house": policy.PoolBalance(221, 300)}


async def test_a_failing_finish_is_reported_and_swallowed(monkeypatch, caplog, faults):
    monkeypatch.setattr(policy, "SPONSOR_FINISH_BUDGET_S", 0.01)

    async def slow(ctx, grant, outcome):
        await asyncio.sleep(1)
    with caplog.at_level(logging.WARNING, logger="treg"):
        await _sponsor_registry(finish=slow).sponsor_finish(SPONSORED, policy.SponsorGrant(), policy.SponsorOutcome.FAILED)
    _assert_failed(caplog, faults, "sponsor_finish", "TimeoutError", "dropped", 10)


async def test_finish_runs_to_the_end_when_the_call_is_cancelled():
    started, released = asyncio.Event(), []

    async def finish(ctx, grant, outcome):
        started.set()
        await asyncio.sleep(0.02)
        released.append(outcome)
    registry = _sponsor_registry(finish=finish)
    call = asyncio.ensure_future(registry.sponsor_finish(SPONSORED, policy.SponsorGrant(), policy.SponsorOutcome.FAILED))
    await started.wait()
    call.cancel()
    with pytest.raises(asyncio.CancelledError):
        await call
    assert released == []
    await asyncio.sleep(0.05)
    assert released == [policy.SponsorOutcome.FAILED]


async def test_sponsor_finish_passes_cost_micro_only_to_handlers_that_accept_it():
    legacy_seen: list[tuple] = []
    kw_seen: list[tuple] = []
    var_seen: list[tuple] = []

    async def legacy(ctx, grant, outcome):
        legacy_seen.append((outcome,))

    async def with_cost(ctx, grant, outcome, *, cost_micro=None):
        kw_seen.append((outcome, cost_micro))

    async def with_kwargs(ctx, grant, outcome, **kw):
        var_seen.append((outcome, kw.get("cost_micro")))

    grant = policy.SponsorGrant(handle="g")
    await _sponsor_registry(finish=legacy).sponsor_finish(
        SPONSORED, grant, policy.SponsorOutcome.SERVED, cost_micro=2_500)
    reg_kw = _sponsor_registry(finish=with_cost)
    await reg_kw.sponsor_finish(SPONSORED, grant, policy.SponsorOutcome.SERVED, cost_micro=2_500)
    await reg_kw.sponsor_finish(SPONSORED, grant, policy.SponsorOutcome.SERVED)
    await reg_kw.sponsor_finish(SPONSORED, grant, policy.SponsorOutcome.FAILED)
    await reg_kw.sponsor_finish(SPONSORED, grant, policy.SponsorOutcome.FAILED, cost_micro=700)
    await _sponsor_registry(finish=with_kwargs).sponsor_finish(
        SPONSORED, grant, policy.SponsorOutcome.SERVED, cost_micro=400)

    assert legacy_seen == [(policy.SponsorOutcome.SERVED,)]
    assert kw_seen == [
        (policy.SponsorOutcome.SERVED, 2_500),
        (policy.SponsorOutcome.SERVED, SPONSORED.estimate_micro),
        (policy.SponsorOutcome.FAILED, 0),
        (policy.SponsorOutcome.FAILED, 700),
    ]
    assert var_seen == [(policy.SponsorOutcome.SERVED, 400)]


class _Sponsoring:
    api_version = policy.POLICY_API_VERSION

    def install(self, app, registry):
        if not hasattr(registry, "on_sponsor"):
            raise RuntimeError("this treg has no sponsor points")
        registry.on_sponsor(pools=[HOUSE], admission=_grant, finish=_done, balance=_balance)


def test_an_extension_finds_the_sponsor_points_by_feature_on_api_version_1(monkeypatch):
    monkeypatch.setattr(policy, "registry", policy.registry)
    assert policy.POLICY_API_VERSION == 1
    _entry_points(monkeypatch, daily=_Sponsoring())
    assert policy.load_extensions(object(), "daily") == ["daily"]
    assert policy.registry.sponsor_pool_for("p.search", source="") is not None
    assert policy.registry.sponsor_pool_for("p.other", source="") is None
