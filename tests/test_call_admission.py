"""The `call_admission` decision point on the call path.

Asked only before treg's own money pays, with the facts its context promises and no pooled
connection held; a refusal is a 403 that names the remedy and leaves no hold behind.
"""
import logging
import time
from types import SimpleNamespace

import pytest
from httpx import AsyncClient
from sqlalchemy.exc import OperationalError
from sqlmodel import select

from treg import audit, policy
from treg.domain import money as ledger
from treg.domain.governance import teams
from treg.infra.db import session_maker
from treg.models import Hold, LedgerEntry, Membership, Org, User

from test_marketplace_call import EP, EP_MICRO, _balance, platform_on  # noqa: F401 - fixture reuse
from test_mcp_directory import _call_tool as _directory_call_tool, paired_mcp_session
from test_routing import ROUTED, _relay_by_provider, enrichment_on  # noqa: F401 - fixture reuse
from treg.application.call import admission as admission_rules, service as call_service
from treg.application.call.types import Origin

SIGNUP_EMAIL = "tim@superdesign.dev"  # the `clients` fixture's verified owner


@pytest.fixture
def admission(monkeypatch, connections_held_here):
    """A registered handler that records what it was asked, with how many pooled connections the
    asking call holds, and answers `state["decision"]`."""
    state = {"decision": policy.CallDecision.ALLOW, "raise": None, "asked": []}

    async def handler(ctx):
        state["asked"].append((ctx, connections_held_here()))
        if state["raise"] is not None:
            raise state["raise"]
        return state["decision"]
    registry = policy.PolicyRegistry()
    registry.on_call_admission(handler)
    monkeypatch.setattr(policy, "registry", registry)
    return state


async def _org_id(clients: AsyncClient) -> int:
    return (await clients.get("/orgs")).json()[0]["org_id"]


async def test_a_platform_call_asks_with_the_promised_facts(clients, platform_on, admission):
    org_id = await _org_id(clients)
    r = await clients.get(f"/call/{EP}?aweme_id=7")
    assert r.status_code == 200, r.text
    [(ctx, checked_out)] = admission["asked"]
    assert checked_out == 0, "no pooled connection may wait on the extension"
    assert (ctx.org_id, ctx.caller_email, ctx.owner_email) == (org_id, SIGNUP_EMAIL, SIGNUP_EMAIL)
    assert (ctx.endpoint_id, ctx.provider, ctx.platform, ctx.funding) == (EP, "tikhub", "tiktok", "platform")
    assert ctx.estimate_micro == EP_MICRO and ctx.org_has_paid is False
    assert ctx.org_created_at is not None and ctx.user_id
    assert await _balance(clients) == 1_000_000 - EP_MICRO


async def test_a_platform_call_asks_from_the_address_treg_resolved(clients, platform_on, admission, monkeypatch):
    from treg.config import get_settings
    monkeypatch.setattr(get_settings(), "client_ip_header", "cf-connecting-ip")
    monkeypatch.setattr(get_settings(), "client_asn_header", "X-Edge-Asn")
    r = await clients.get(f"/call/{EP}?aweme_id=7", headers={"CF-Connecting-IP": "203.0.113.8", "X-Edge-Asn": "64500"})
    assert r.status_code == 200, r.text
    async with paired_mcp_session() as session:
        out = await _directory_call_tool(session, "call", {"endpoint_id": EP, "params": {"aweme_id": "7"},
                                                           "headers": {"CF-Connecting-IP": "6.6.6.6"}},
                                         clients.headers["X-Treg-Token"],
                                         {"CF-Connecting-IP": "203.0.113.9", "X-Edge-Asn": "64501"}, path="/mcp/")
        assert out["status"] == 200, out
        out = await _directory_call_tool(session, "call", {"endpoint_id": EP, "params": {"aweme_id": "8"}},
                                         clients.headers["X-Treg-Token"], path="/mcp/")
    assert out["status"] == 200, out
    assert [(ctx.client_ip, ctx.client_asn) for ctx, _ in admission["asked"]] == [
        ("203.0.113.8", "64500"), ("203.0.113.9", "64501"), ("", "")]


async def test_a_denied_call_is_a_403_with_the_remedy_and_moves_no_money(clients, platform_on, admission):
    admission["decision"] = policy.CallDecision.DENY
    org_id = await _org_id(clients)
    r = await clients.get(f"/call/{EP}?aweme_id=7")
    assert r.status_code == 403, r.text
    d = r.json()["detail"]
    assert (d["error"], d["endpoint_id"], d["provider"], d["topup_url"]) == (
        "funds_required", EP, "tikhub", "/app#billing")
    assert "add funds" in d["message"] and "treg connections connect --provider tikhub" in d["message"]
    assert "Nothing was charged" in d["message"]
    assert await _balance(clients) == 1_000_000
    async with session_maker() as db:
        assert (await db.execute(select(Hold).where(Hold.org_id == org_id))).first() is None
        kinds = (await db.execute(select(LedgerEntry.kind).where(LedgerEntry.org_id == org_id))).scalars().all()
    assert set(kinds) == {"grant"}, "a refusal before the reserve writes no money entry"
    await audit.drain()
    row = (await clients.get("/calls")).json()[0]
    assert (row["status_code"], row["refused_by"], row["cost_charged_micro"]) == (403, "policy", 0)


async def test_a_team_that_already_paid_is_not_told_to_add_funds(clients, platform_on, admission):
    admission["decision"] = policy.CallDecision.DENY
    org_id = await _org_id(clients)
    async with session_maker() as db:
        await ledger.topup(db, org_id, 5_000_000, "pi_admission_paid")
        await db.commit()
    r = await clients.get(f"/call/{EP}?aweme_id=7")
    assert r.status_code == 403, r.text
    d = r.json()["detail"]
    assert d["error"] == "own_key_required" and "topup_url" not in d
    assert "add funds" not in d["message"] and "treg connections connect --provider tikhub" in d["message"]


async def test_a_team_that_bought_credit_says_so(clients, platform_on, admission):
    org_id = await _org_id(clients)
    async with session_maker() as db:
        await ledger.topup(db, org_id, 5_000_000, "pi_admission_test")
        await db.commit()
    assert (await clients.get(f"/call/{EP}?aweme_id=7")).status_code == 200
    assert admission["asked"][0][0].org_has_paid is True


async def test_an_agent_identity_carries_its_owner(clients, platform_on, admission):
    org_id = await _org_id(clients)
    agent = (await clients.post(f"/orgs/{org_id}/agents", json={"name": "Worker"})).json()
    r = await clients.get(f"/call/{EP}?aweme_id=7", headers={"X-Treg-Token": agent["token"]})
    assert r.status_code == 200, r.text
    ctx = admission["asked"][0][0]
    assert ctx.caller_email.endswith("@agents.treg.local") and ctx.owner_email == SIGNUP_EMAIL


async def test_a_call_on_the_teams_own_key_never_asks(clients, platform_on, admission):
    admission["decision"] = policy.CallDecision.DENY
    await clients.post("/secrets", json={"name": "tikhub", "value": "OWN-KEY"})
    r = await clients.get(f"/call/{EP}?aweme_id=7")
    assert r.status_code == 200, r.text
    assert admission["asked"] == []


async def test_a_failing_extension_lets_the_call_through(clients, platform_on, admission, caplog, monkeypatch):
    monkeypatch.setattr(policy, "_failed_logged", {})
    admission["raise"] = RuntimeError("private-rule-name")
    with caplog.at_level(logging.WARNING, logger="treg"):
        r = await clients.get(f"/call/{EP}?aweme_id=7")
    assert r.status_code == 200, r.text
    assert "event=policy_failed point=call_admission error=RuntimeError outcome=allow" in caplog.text
    assert "private-rule-name" not in caplog.text + r.text
    assert await _balance(clients) == 1_000_000 - EP_MICRO


async def test_without_a_handler_nothing_is_asked(clients, platform_on, monkeypatch):
    registry = policy.PolicyRegistry()
    monkeypatch.setattr(policy, "registry", registry)
    assert registry.asks_call_admission is False
    assert (await clients.get(f"/call/{EP}?aweme_id=7")).status_code == 200


async def test_a_denied_call_does_not_hold_its_idempotency_key(clients, platform_on, admission):
    """After the team adds funds, the same key runs the call instead of replaying the refusal."""
    admission["decision"] = policy.CallDecision.DENY
    headers = {"Idempotency-Key": "admission-retry-1"}
    assert (await clients.get(f"/call/{EP}?aweme_id=7", headers=headers)).status_code == 403
    admission["decision"] = policy.CallDecision.ALLOW
    r = await clients.get(f"/call/{EP}?aweme_id=7", headers=headers)
    assert r.status_code == 200, r.text
    assert r.headers["X-Treg-Cost-Micro"] == str(EP_MICRO)


async def test_a_routed_job_refused_everywhere_answers_the_refusal_not_a_502(
    clients, enrichment_on, admission, monkeypatch,
):
    admission["decision"] = policy.CallDecision.DENY
    seen = []
    monkeypatch.setattr(call_service, "relay", _relay_by_provider({"*": []}, seen))
    before = await _balance(clients)
    r = await clients.post(f"/call/{ROUTED}", json={"full_name": "Patrick Collison", "domain": "stripe.com"})
    assert r.status_code == 403, r.text
    d = r.json()["detail"]
    assert (d["error"], d["endpoint_id"], d["topup_url"]) == ("funds_required", ROUTED, "/app#billing")
    assert len(d["tried"]) == len(admission["asked"]) > 1
    assert {t["outcome"] for t in d["tried"]} == {"skipped"}
    assert seen == [] and await _balance(clients) == before, "nothing reached a provider or moved money"


async def test_a_routed_job_moves_past_a_refused_candidate(clients, enrichment_on, monkeypatch):
    """A refusal is about one candidate's way of paying: it skips without spending the error allowance."""
    asked = []

    async def handler(ctx):
        asked.append(ctx.provider)
        return policy.CallDecision.DENY if ctx.provider == "tomba" else policy.CallDecision.ALLOW
    registry = policy.PolicyRegistry()
    registry.on_call_admission(handler)
    monkeypatch.setattr(policy, "registry", registry)
    hit = {"data": {"email": "patrick@stripe.com", "score": 95, "first_name": "Patrick",
                    "last_name": "Collison", "verification": {"status": "valid"}}}
    seen = []
    monkeypatch.setattr(call_service, "relay", _relay_by_provider({"*": [(200, hit)] * 6}, seen))
    r = await clients.post(f"/call/{ROUTED}", json={"full_name": "Patrick Collison", "domain": "stripe.com"})
    assert r.status_code == 200, r.text
    assert asked[0] == "tomba" and len(asked) >= 2
    assert r.headers["X-Treg-Served-By"].split(".")[0] != "tomba"
    assert [p for p, *_ in seen] and "tomba" not in [p for p, *_ in seen]


@pytest.mark.parametrize(("path", "tool"), [("/mcp/", "call"), ("/mcp/v2/", "catalog_call_read")])
async def test_over_mcp_the_refusal_carries_no_payment_link(clients, platform_on, admission, path, tool):
    """The policy the 402 path already keeps: nothing on MCP points a user at a payment page."""
    admission["decision"] = policy.CallDecision.DENY
    async with paired_mcp_session() as session:
        out = await _directory_call_tool(session, tool, {"endpoint_id": EP, "params": {"aweme_id": "7"}},
                                         clients.headers["X-Treg-Token"], path=path)
    assert out["status"] == 403, out
    blob = str(out)
    assert "topup_url" not in blob and "http://" not in blob and "https://" not in blob, blob
    assert "treg won't pay for this call" in out["hint"]
    assert "treg connections connect --provider tikhub" in blob, "the own-key way out survives"


async def test_call_media_carries_no_payment_link_either(clients, admission, monkeypatch):
    from treg.config import get_settings
    monkeypatch.setenv("TREG_PLATFORM_KEY_MINIMAX", "PLATFORM-MINIMAX-KEY")
    monkeypatch.setenv("TREG_PLATFORM_PROVIDERS", "minimax")
    get_settings.cache_clear()
    admission["decision"] = policy.CallDecision.DENY
    try:
        async with paired_mcp_session() as session:
            out = await _directory_call_tool(session, "call_media", {
                "endpoint_id": "minimax.voice-gen.speech-2-8-turbo",
                "body": {"model": "speech-2.8-turbo", "text": "hello", "stream": False, "output_format": "url",
                         "voice_setting": {"voice_id": "English_expressive_narrator"}}},
                clients.headers["X-Treg-Token"], path="/mcp/")
    finally:
        get_settings.cache_clear()
    assert out["status"] == 403, out
    assert admission["asked"][0][0].platform == "voice-gen"
    blob = str(out)
    assert "topup_url" not in blob and "http://" not in blob and "https://" not in blob, blob


async def test_a_refunded_top_up_does_not_count_as_paid(clients, platform_on, admission):
    admission["decision"] = policy.CallDecision.DENY
    org_id = await _org_id(clients)
    async with session_maker() as db:
        block = await ledger.topup(db, org_id, 5_000_000, "pi_admission_refunded")
        await db.commit()
    async with session_maker() as db:
        await ledger.revoke_in_transaction(db, org_id, [ledger.RevokeTarget(block.id, 5_000_000)])
        await db.commit()
    r = await clients.get(f"/call/{EP}?aweme_id=7")
    assert r.status_code == 403 and r.json()["detail"]["error"] == "funds_required", r.text
    assert admission["asked"][0][0].org_has_paid is False


async def test_a_routed_job_skipped_for_mixed_reasons_answers_the_refusal(clients, enrichment_on, monkeypatch):
    """One candidate refused, the rest over the caller's ceiling: the answer names the remedy that
    applies to this team, not only the ceiling."""
    async def handler(ctx):
        return policy.CallDecision.DENY if ctx.provider == "tomba" else policy.CallDecision.ALLOW
    registry = policy.PolicyRegistry()
    registry.on_call_admission(handler)
    monkeypatch.setattr(policy, "registry", registry)
    monkeypatch.setattr(call_service, "relay", _relay_by_provider({"*": []}, []))
    r = await clients.post(f"/call/{ROUTED}", json={"full_name": "Patrick Collison", "domain": "stripe.com"},
                           headers={"X-Treg-Route-Max-Cost": "0.012"})
    assert r.status_code == 403, r.text
    d = r.json()["detail"]
    assert d["error"] == "funds_required" and d["endpoint_id"] == ROUTED
    assert {t["outcome"] for t in d["tried"]} == {"skipped"} and len(d["tried"]) > 1


@pytest.fixture
def facts_reads(monkeypatch):
    """Every team whose facts were read from the database, in order."""
    reads = []
    real = admission_rules._read_team_facts

    async def read(db, org_id):
        reads.append(org_id)
        return await real(db, org_id)
    monkeypatch.setattr(admission_rules, "_read_team_facts", read)
    return reads


@pytest.fixture
def pass_time(monkeypatch):
    """`pass_time(s)` moves the facts' clock, and nothing else's, forward."""
    ahead = [0.0]
    monkeypatch.setattr(admission_rules, "_now", lambda: time.monotonic() + ahead[0])

    def step(seconds):
        ahead[0] += seconds
    return step


async def _pay(org_id: int, ref: str = "pi_facts"):
    async with session_maker() as db:
        block = await ledger.topup(db, org_id, 5_000_000, ref)
        await db.commit()
    return block.id


async def _refund(org_id: int, block_id) -> None:
    async with session_maker() as db:
        await ledger.revoke_in_transaction(db, org_id, [ledger.RevokeTarget(block_id, 5_000_000)])
        await db.commit()


async def _facts(org_id: int):
    async with session_maker() as db:
        return await admission_rules._team_facts(db, org_id, None)


async def test_a_paid_teams_facts_are_reused_and_the_decision_is_not(
    clients, platform_on, admission, facts_reads,
):
    org_id = await _org_id(clients)
    agent = (await clients.post(f"/orgs/{org_id}/agents", json={"name": "Worker"})).json()
    await _pay(org_id)
    assert (await clients.get(f"/call/{EP}?aweme_id=7")).status_code == 200
    admission["decision"] = policy.CallDecision.DENY
    r = await clients.get(f"/call/{EP}?aweme_id=8", headers={"X-Treg-Token": agent["token"]})
    assert r.status_code == 403 and r.json()["detail"]["error"] == "own_key_required", r.text
    assert facts_reads == [org_id]
    [(first, _), (second, checked_out)] = admission["asked"]
    assert checked_out == 0, "no pooled connection may wait on the extension"
    assert (second.owner_email, second.org_has_paid) == (SIGNUP_EMAIL, True)
    assert first.caller_email == SIGNUP_EMAIL and second.caller_email.endswith("@agents.treg.local")
    assert second.api_key_id != first.api_key_id


async def test_reused_facts_still_end_the_callers_transaction(clients, admission):
    org_id = await _org_id(clients)
    await _pay(org_id)
    await _facts(org_id)
    mk = SimpleNamespace(endpoint_id=EP, provider="tikhub", billed_oauth=False, estimate_micro=17)
    caller = SimpleNamespace(org_id=org_id, user=SimpleNamespace(id=1, email=SIGNUP_EMAIL),
                             org=SimpleNamespace(created_at=None), api_key_id=None)
    async with session_maker() as db:
        for estimate in (17, 18):
            await db.get(Membership, 1, populate_existing=True)
            assert db.in_transaction()
            mk.estimate_micro = estimate
            await admission_rules.admit(db, mk, caller, Origin())
            assert not db.in_transaction()
    assert [(ctx.estimate_micro, held) for ctx, held in admission["asked"]] == [(17, 0), (18, 0)]


async def test_a_purchase_counts_on_the_next_call(clients, platform_on, admission, facts_reads):
    org_id = await _org_id(clients)
    await clients.get(f"/call/{EP}?aweme_id=7")
    await clients.get(f"/call/{EP}?aweme_id=8")
    await _pay(org_id)
    await clients.get(f"/call/{EP}?aweme_id=9")
    assert [ctx.org_has_paid for ctx, _ in admission["asked"]] == [False, False, True]
    assert facts_reads == [org_id] * 3, "an unpaid answer is never reused"


async def test_a_refund_counts_once_the_facts_expire(clients, facts_reads, pass_time):
    org_id = await _org_id(clients)
    block_id = await _pay(org_id)
    assert (await _facts(org_id)).has_paid
    await _refund(org_id, block_id)
    pass_time(admission_rules.FACTS_TTL_S - 5)
    assert (await _facts(org_id)).has_paid and len(facts_reads) == 1
    pass_time(5)
    assert not (await _facts(org_id)).has_paid, "reuse must not extend the lifetime"
    assert len(facts_reads) == 2


async def test_a_new_first_owner_counts_once_the_facts_expire(clients, pass_time):
    org_id = await _org_id(clients)
    await _pay(org_id)
    assert (await _facts(org_id)).owner_email == SIGNUP_EMAIL
    async with session_maker() as db:
        old = (await db.execute(select(Membership).where(
            Membership.org_id == org_id, Membership.role == "owner"))).scalars().one()
        old.role = "member"
        user = User(email="next-owner@example.com")
        db.add_all([old, user])
        await db.flush()
        db.add(Membership(org_id=org_id, user_id=user.id, role="owner", token_hash="next-owner"))
        await db.commit()
    assert (await _facts(org_id)).owner_email == SIGNUP_EMAIL
    pass_time(admission_rules.FACTS_TTL_S)
    assert (await _facts(org_id)).owner_email == "next-owner@example.com"


async def test_each_team_has_its_own_facts(clients):
    from conftest import seed_teams
    org_id = await _org_id(clients)
    await seed_teams(901)
    await _pay(org_id)
    assert (await _facts(org_id)).has_paid
    other = await _facts(901)
    assert (other.has_paid, other.owner_email) == (False, None)
    assert list(admission_rules._paid_teams) == [(org_id, None)]


async def test_a_new_team_on_a_deleted_teams_id_has_its_own_facts(clients, admission):
    """SQLite gives out the highest deleted id again; here the id is named, so Postgres runs it too."""
    from conftest import seed_teams
    mk = SimpleNamespace(endpoint_id=EP, provider="tikhub", billed_oauth=False, estimate_micro=17)

    async def ask():
        async with session_maker() as db:
            org = await db.get(Org, 901)
            caller = SimpleNamespace(org_id=901, user=SimpleNamespace(id=1, email=SIGNUP_EMAIL),
                                     org=SimpleNamespace(created_at=org.created_at), api_key_id=None)
            await admission_rules.admit(db, mk, caller, Origin())

    await seed_teams(901)
    await _pay(901)
    await ask()
    async with session_maker() as db:
        await teams.cascade_delete_org(await db.get(Org, 901), db)
        await db.commit()
    await seed_teams(901)
    await ask()
    assert [ctx.org_has_paid for ctx, _ in admission["asked"]] == [True, False]


async def test_the_facts_kept_are_bounded(clients, monkeypatch):
    async def read(_db, _org_id):
        return admission_rules.TeamFacts(owner_email=None, has_paid=True)
    monkeypatch.setattr(admission_rules, "_read_team_facts", read)
    monkeypatch.setattr(admission_rules, "FACTS_MAX_TEAMS", 2)
    for org_id in (1, 2, 3):
        await admission_rules._team_facts(None, org_id, None)
    assert list(admission_rules._paid_teams) == [(2, None), (3, None)]


async def test_a_failed_read_fails_the_call_and_is_not_kept(clients, admission, monkeypatch, pass_time):
    org_id = await _org_id(clients)
    await _pay(org_id)
    await _facts(org_id)
    pass_time(admission_rules.FACTS_TTL_S)
    real = admission_rules._read_team_facts

    async def broken(_db, _org_id):
        raise OperationalError("select", {}, Exception("down"))
    monkeypatch.setattr(admission_rules, "_read_team_facts", broken)
    caller = SimpleNamespace(org_id=org_id, org=SimpleNamespace(created_at=None))
    async with session_maker() as db:
        for _ in range(2):
            with pytest.raises(OperationalError):
                await admission_rules.admit(db, SimpleNamespace(), caller, Origin())
    assert admission["asked"] == []
    monkeypatch.setattr(admission_rules, "_read_team_facts", real)
    assert (await _facts(org_id)).has_paid
