"""Policy extension contract: loading, failure handling, and the signup_credit point end to end."""
import asyncio
import logging
import os
from types import SimpleNamespace

import pytest
from sqlmodel import select

from conftest import verified_identity, unproven_member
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


def _assert_failed(caplog, faults, error):
    assert f"event=policy_failed point=signup_credit error={error} outcome=grant" in caplog.text
    assert faults == [{"component": "policy", "fault_type": "PolicyFailed", "value": f"signup_credit {error}"}]


async def test_failing_handler_falls_back_to_grant(caplog, faults):
    async def handler(ctx):
        raise ValueError("rule-name-123")
    with caplog.at_level(logging.WARNING, logger="treg"):
        assert await _registry(handler).signup_credit(CTX) is policy.CreditDecision.GRANT
    _assert_failed(caplog, faults, "ValueError")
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
    assert f"event=policy_failed point=call_admission error={error} outcome=allow" in caplog.text
    assert faults == [{"component": "policy", "fault_type": "PolicyFailed",
                       "value": f"call_admission {error}"}]
    assert "rule-name-123" not in caplog.text + repr(faults)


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
    r = await client.post("/orgs", json={"name": name}, headers={"X-Treg-Token": token})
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
    token = await verified_identity(clients, "Farm.Er+one@GMail.com")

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
    monkeypatch.setattr(policy.time, "monotonic", lambda: clock[0])
    registry = _call_registry(_raises)
    with caplog.at_level(logging.WARNING, logger="treg"):
        for _ in range(3):
            assert await registry.call_admission(CALL) is policy.CallDecision.ALLOW
        clock[0] += policy._FAILED_LOG_EVERY_S
        assert await registry.call_admission(CALL) is policy.CallDecision.ALLOW
    lines = [r.getMessage() for r in caplog.records if "event=policy_failed" in r.getMessage()]
    assert lines == [
        "event=policy_failed point=call_admission error=ValueError outcome=allow suppressed=0",
        "event=policy_failed point=call_admission error=ValueError outcome=allow suppressed=2",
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
    monkeypatch.setattr(kv, "_note_fault", lambda exc: None)
    store = kv.RedisStore("redis://127.0.0.1:1/0")
    monkeypatch.setattr(kv, "store", lambda: store)
    try:
        assert await policy.count_use("origin-a", 60) is None
        assert await store.take("origin-a", 5, 60) is False, "a budget nobody can read is spent"
    finally:
        await store.aclose()


@pytest.mark.skipif(not os.environ.get("TREG_TEST_KV_URL"), reason="set TREG_TEST_KV_URL to a scratch Redis")
async def test_count_use_on_a_real_store(monkeypatch):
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
