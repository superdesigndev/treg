"""Sponsored calls: a call the deployment's policy extension pays for (`policy.on_sponsor`).

Served on treg's key with no money moved and nothing recorded but its call event: no hold, no
ledger entry, no call record, no idempotency row, no archive. Admitted by `sponsor_admission`
after the caller's own gates, and finished exactly once on every path. `free` is a client of the
sponsored service (`bootstrap_sponsored`), forwarding as the main service does; the service's own
entry (forwarding, the caller cache) is pinned in test_sponsored_service.py.
"""
from __future__ import annotations

import asyncio
import re
from types import SimpleNamespace

import httpx
import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import event
from sqlmodel import select

from treg import archive, audit, crypto, mcp, policy
from treg.api import app as registry_app
from treg.application.call import first_free_call, keyslots, service as call_service, sponsored as sponsored_call
from treg.application.call.run import answer_headers
from treg.bootstrap_sponsored import create_sponsored_app
from treg.config import PRIMARY_SLOT, get_settings
from treg.domain.identity import api_keys
from treg.infra.db import _engines, session_maker
from treg.models import CallRecord, Feedback, Hold, IdempotentCall, LedgerEntry, Membership, User
from treg.routers.sponsored import CLIENT_ASN_HEADER, CLIENT_IP_HEADER, FORWARD_HEADER

from test_call_events import _flushed, events_on  # noqa: F401 - fixture reuse
from test_marketplace_call import _balance
from test_routing import _relay_by_provider

CLIENT_IP, CLIENT_ASN = "203.0.113.9", "64500"
FORWARD_TOKEN = "forward-secret"
SPONSORED_ID = re.compile(r"^sf1_[0-9a-f]{32}$")
EP = "serpapi.google.serp.organic"   # GET, cost.type per_success, in the sponsored scope
EP_MICRO = 15_000                     # $0.015 a call
NOT_SPONSORED = "serpapi.youtube.search.videos"
PER_ROW = "icypeas.companies.search"   # a price per started 50 companies returned
PER_BLOCK_MICRO = 19_000               # $0.019 a block
REPORTED = "crawl4ai.wikipedia.search.articles"   # POST, the provider reports its charge
QUERY = {"engine": "google", "q": "coffee"}


async def test_upstream_cannot_forge_an_internal_outcome():
    answer = SimpleNamespace(raw_headers=((b"X-Treg-Sponsored-Outcome", b"provider-finalized"),
                                          (b"x-treg-sponsored-outcome", b"db_pool"), (b"retry-after", b"1")))
    assert await answer_headers(SimpleNamespace(answer=answer), guidance=False) == ((b"retry-after", b"1"),)


@pytest.fixture
def platform_on(monkeypatch):
    """treg's own key for EP's provider, the way a deploy turns it on."""
    monkeypatch.setenv("TREG_PLATFORM_KEY_SERPAPI", "PLATFORM-SERPAPI-KEY")
    monkeypatch.setenv("TREG_PLATFORM_PROVIDERS", "serpapi")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.fixture
def sponsor(request, monkeypatch):
    """A deployment that sponsors EP (or the endpoints a test passes as its param): admission
    answers `state["answer"]` (a grant by default) and records what it was asked; finish records
    each grant it is handed back."""
    state: dict = {"answer": None, "raise": None, "asked": [], "finished": [], "costs": [], "done": asyncio.Event()}

    async def admission(ctx):
        state["asked"].append(ctx)
        if state["raise"] is not None:
            raise state["raise"]
        if isinstance(state["answer"], list):
            return state["answer"].pop(0)
        if state["answer"] is not None:
            return state["answer"]
        return policy.SponsorGrant(handle=("taken", len(state["asked"])))

    async def finish(ctx, grant, outcome, *, cost_micro=None):
        state["finished"].append((ctx, grant, outcome))
        state["costs"].append(cost_micro)
        state["done"].set()

    async def balance(ctx):
        return {}

    param = getattr(request, "param", [EP])
    pool = dict(param) if isinstance(param, dict) else {"endpoints": param}
    registry = policy.PolicyRegistry()
    registry.on_sponsor(pools=[policy.SponsorPool(id="house", **pool)],
                        admission=admission, finish=finish, balance=balance)
    monkeypatch.setattr(policy, "registry", registry)
    return state


class _statements:
    """Every SQL statement run while the block is open, on every engine."""

    def __enter__(self) -> list[str]:
        self.seen: list[str] = []
        self.engines = {id(e.sync_engine): e.sync_engine for e in _engines}.values()
        for engine in self.engines:
            event.listen(engine, "before_cursor_execute", self._record)
        return self.seen

    def _record(self, conn, cursor, statement, *args):
        self.seen.append(statement.lower())

    def __exit__(self, *exc) -> None:
        for engine in self.engines:
            event.remove(engine, "before_cursor_execute", self._record)


@pytest.fixture
def forwarding(monkeypatch):
    """The secret the main service forwards with, as a deploy sets it on both services."""
    monkeypatch.setenv("TREG_SPONSORED_FORWARD_TOKEN", FORWARD_TOKEN)
    get_settings.cache_clear()
    yield {FORWARD_HEADER: FORWARD_TOKEN, CLIENT_IP_HEADER: CLIENT_IP, CLIENT_ASN_HEADER: CLIENT_ASN}
    get_settings.cache_clear()


@pytest.fixture
async def free(clients, forwarding):
    """A client of the sponsored service, signed in as the `clients` owner and forwarded as the
    main service forwards. Created before `sponsor`, whose registry replaces the one it loads."""
    sponsored = create_sponsored_app()
    sponsored.state.http = registry_app.state.http
    async with AsyncClient(transport=ASGITransport(app=sponsored), base_url="http://free",
                           headers={"X-Treg-Token": clients.headers["X-Treg-Token"], **forwarding}) as c:
        c.app = sponsored
        yield c


async def _org_id(clients: AsyncClient) -> int:
    return (await clients.get("/orgs")).json()[0]["org_id"]


async def _nothing_recorded(org_id: int) -> None:
    await audit.drain()
    async with session_maker() as db:
        assert (await db.execute(select(CallRecord).where(CallRecord.org_id == org_id))).first() is None
        assert (await db.execute(select(IdempotentCall))).first() is None
        assert (await db.execute(select(Hold).where(Hold.org_id == org_id))).first() is None
        kinds = (await db.execute(select(LedgerEntry.kind).where(LedgerEntry.org_id == org_id))).scalars().all()
    assert set(kinds) == {"grant"}


# ---- the call ------------------------------------------------------------------------------------

async def test_a_sponsored_call_costs_nothing_and_records_nothing(clients, free, platform_on, sponsor, posthog_events):
    org_id = await _org_id(clients)
    before = await _balance(clients)
    r = await free.get(f"/call/{EP}", params=QUERY)
    assert r.status_code == 200, r.text
    assert r.headers["X-Treg-Cost-Micro"] == "0"
    assert SPONSORED_ID.match(r.headers["X-Treg-Call-Id"])
    assert "X-Treg-Hint" not in r.headers and "X-Treg-Review" not in r.headers
    assert await _balance(clients) == before
    [event] = await posthog_events()
    props = event["properties"]
    assert props["funding"] == "sponsored" and props["charged_micro"] == 0
    assert props["sponsored_charge_micro"] == EP_MICRO
    assert "sponsor_refusal_reason" not in props
    await _nothing_recorded(org_id)
    [(_, grant, outcome)] = sponsor["finished"]
    assert grant.handle == ("taken", 1) and outcome is policy.SponsorOutcome.SERVED


async def test_admission_is_asked_with_the_sponsored_context(clients, free, platform_on, sponsor):
    org_id = await _org_id(clients)
    r = await free.get(f"/call/{EP}", params=QUERY)
    assert r.status_code == 200, r.text
    [ctx] = sponsor["asked"]
    assert (ctx.funding, ctx.endpoint_id, ctx.provider, ctx.platform) == ("sponsored", EP, "serpapi", "google")
    assert (ctx.org_id, ctx.caller_email, ctx.owner_email) == (org_id, "tim@superdesign.dev", "tim@superdesign.dev")
    assert (ctx.client_ip, ctx.client_asn) == (CLIENT_IP, CLIENT_ASN)
    assert ctx.estimate_micro == EP_MICRO and ctx.org_has_paid is False and ctx.org_created_at is not None
    assert sponsor["finished"][0][0] is ctx


async def test_a_known_caller_costs_the_call_no_team_read(clients, free, platform_on, sponsor):
    """The caller's facts arrive with it: resolution reads no tool, connection or pin, and the
    gates read no deny rule or member cap, so a caller the service already knows costs the call no
    team read at all."""
    assert (await free.get(f"/call/{EP}", params=QUERY)).status_code == 200
    await api_keys.drain_last_used()
    await first_free_call.drain()
    with _statements() as reads:
        r = await free.get(f"/call/{EP}", params=QUERY)
    assert r.status_code == 200, r.text
    for table in ("tool", "secret", "capabilitypin", "denyrule", "membership", "apikey", "callrecord",
                  "idempotentcall", "hold", "ledgerentry", "org", "user"):
        assert not [s for s in reads if re.search(rf'\b(from|join|into|update)\s+"?{table}"?\b', s)], (table, reads)


async def test_the_call_event_says_who_paid_and_on_which_account(clients, free, platform_on, sponsor, events_on):
    r = await free.get(f"/call/{EP}", params=QUERY)
    assert r.status_code == 200, r.text
    [e] = await _flushed(events_on)
    assert e["call_ref"] == r.headers["X-Treg-Call-Id"] and e["endpoint_id"] == EP
    assert e["input_meta"]["funding"] == "sponsored"
    assert e["input_meta"]["key_slot"] == PRIMARY_SLOT
    assert e["credential_tier"] == "platform"


async def test_an_idempotency_key_is_ignored(clients, free, platform_on, sponsor, monkeypatch):
    seen = []
    monkeypatch.setattr(call_service, "relay", _relay_by_provider({"*": [(200, {"data": [1]})] * 2}, seen))
    headers = {"Idempotency-Key": "sponsored-retry-1"}
    first = await free.get(f"/call/{EP}", params=QUERY, headers=headers)
    second = await free.get(f"/call/{EP}", params=QUERY, headers=headers)
    assert first.status_code == second.status_code == 200
    assert "X-Treg-Idempotent-Replay" not in second.headers
    assert len(seen) == 2 and len(sponsor["asked"]) == 2
    assert first.headers["X-Treg-Call-Id"] != second.headers["X-Treg-Call-Id"]
    await _nothing_recorded(await _org_id(clients))


async def test_the_archive_is_neither_read_nor_written(clients, free, platform_on, sponsor, monkeypatch):
    monkeypatch.setenv("TREG_ARCHIVE_MODE", "serve")
    get_settings.cache_clear()
    used = []

    async def lookup(**kwargs):
        used.append("lookup")
        return None

    def record(**kwargs):
        used.append("record")
        return None, None
    monkeypatch.setattr(archive, "lookup", lookup)
    monkeypatch.setattr(archive, "record", record)
    assert (await free.get(f"/call/{EP}", params=QUERY)).status_code == 200
    assert used == []
    assert (await clients.get(f"/call/{EP}", params=QUERY)).status_code == 200
    assert used, "the paid call on the same path does use the archive"
    get_settings.cache_clear()


# ---- finish, once, on every path -------------------------------------------------------------------

@pytest.mark.parametrize(("status", "outcome"), [
    (200, policy.SponsorOutcome.SERVED),
    (500, policy.SponsorOutcome.FAILED),
    (429, policy.SponsorOutcome.FAILED),   # never billed on treg's shared key
    (400, policy.SponsorOutcome.FAILED),   # per_call bills a 4xx only on a reported charge
])
async def test_finish_reports_whether_a_paid_call_would_have_been_charged(
        clients, free, platform_on, sponsor, monkeypatch, status, outcome):
    monkeypatch.setattr(call_service, "relay", _relay_by_provider({"*": [(status, {"data": []})]}, []))
    r = await free.get(f"/call/{EP}", params=QUERY)
    assert r.status_code == status, r.text
    assert r.headers["X-Treg-Cost-Micro"] == "0"
    assert [o for _, _, o in sponsor["finished"]] == [outcome]
    assert sponsor["costs"] == [EP_MICRO if outcome is policy.SponsorOutcome.SERVED else 0]
    await _nothing_recorded(await _org_id(clients))


@pytest.fixture
def crawl4ai_on(monkeypatch):
    monkeypatch.setenv("TREG_PLATFORM_KEY_CRAWL4AI", "PLATFORM-CRAWL4AI-KEY")
    monkeypatch.setenv("TREG_PLATFORM_PROVIDERS", "crawl4ai")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.mark.parametrize("sponsor", [[REPORTED]], indirect=True)
@pytest.mark.parametrize("margin", ["0", "0.5"])
@pytest.mark.parametrize(("charged", "expected_cost", "logged"), [
    ("0.990", 990, []),
    ("0.100", 100, []),
    ("1.300", 1300, [
        f"event=sponsored_charged_above_price endpoint={REPORTED} provider=crawl4ai actual_micro=1300 price_micro=990"]),
])
async def test_a_charge_above_the_price_is_logged(
        clients, free, crawl4ai_on, sponsor, monkeypatch, caplog, margin, charged, expected_cost, logged):
    monkeypatch.setenv("TREG_PLATFORM_MARGIN", margin)
    get_settings.cache_clear()
    rows = {"rows": [{"title": "Rust (programming language)"}]}
    monkeypatch.setattr(call_service, "relay", _relay_by_provider({"*": [(200, rows, {"x-c4-cost": charged})]}, []))
    r = await free.post(f"/call/{REPORTED}", json={"query": "rust"})
    assert r.status_code == 200, r.text
    assert [o for _, _, o in sponsor["finished"]] == [policy.SponsorOutcome.SERVED]
    assert sponsor["costs"] == [expected_cost]
    assert [m for m in caplog.messages if "sponsored_charged_above_price" in m] == logged


@pytest.fixture
def icypeas_on(monkeypatch):
    monkeypatch.setenv("TREG_PLATFORM_KEY_ICYPEAS", "PLATFORM-ICYPEAS-KEY")
    monkeypatch.setenv("TREG_PLATFORM_PROVIDERS", "icypeas")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.mark.parametrize("sponsor", [[PER_ROW]], indirect=True)
@pytest.mark.parametrize("size,blocks", [(10, 1), (100, 2)])
async def test_a_per_row_price_is_admitted_at_the_rows_asked_for_and_finished_at_the_rows_returned(
        clients, free, icypeas_on, sponsor, monkeypatch, size, blocks):
    rows = {"success": True, "leads": [{"name": "Acme"}, {"name": "Bolt"}], "total": 2}
    monkeypatch.setattr(call_service, "relay", _relay_by_provider({"*": [(200, rows)]}, []))
    r = await free.post(f"/call/{PER_ROW}", json={"query": {}, "pagination": {"size": size}})
    assert r.status_code == 200, r.text
    assert r.headers["X-Treg-Cost-Micro"] == "0"
    assert [ctx.estimate_micro for ctx in sponsor["asked"]] == [PER_BLOCK_MICRO * blocks]
    assert [o for _, _, o in sponsor["finished"]] == [policy.SponsorOutcome.SERVED]
    assert sponsor["costs"] == [PER_BLOCK_MICRO]
    await _nothing_recorded(await _org_id(clients))


async def test_a_timeout_finishes_failed(clients, free, platform_on, sponsor, monkeypatch):
    async def timeout(*args, **kwargs):
        raise httpx.ReadTimeout("slow")
    monkeypatch.setattr(call_service, "relay", timeout)
    r = await free.get(f"/call/{EP}", params=QUERY)
    assert r.status_code == 502, r.text
    assert [o for _, _, o in sponsor["finished"]] == [policy.SponsorOutcome.FAILED]


async def test_a_crash_finishes_failed(clients, free, platform_on, sponsor, monkeypatch):
    async def crash(*args, **kwargs):
        raise RuntimeError("bug in the relay")
    monkeypatch.setattr(call_service, "relay", crash)
    r = await free.get(f"/call/{EP}", params=QUERY)
    assert r.status_code == 500, r.text
    assert [o for _, _, o in sponsor["finished"]] == [policy.SponsorOutcome.FAILED]


async def test_a_cancelled_call_finishes_failed(clients, free, platform_on, sponsor, monkeypatch):
    sent = asyncio.Event()

    async def hang(*args, **kwargs):
        sent.set()
        await asyncio.Event().wait()
    monkeypatch.setattr(call_service, "relay", hang)
    call = asyncio.create_task(free.get(f"/call/{EP}", params=QUERY))
    await asyncio.wait_for(sent.wait(), 5)
    call.cancel()
    with pytest.raises(asyncio.CancelledError):
        await call
    await asyncio.wait_for(sponsor["done"].wait(), 5)
    assert [o for _, _, o in sponsor["finished"]] == [policy.SponsorOutcome.FAILED]


async def test_a_call_past_its_deadline_is_stopped_with_a_504_and_finishes_failed_once(
        clients, free, platform_on, sponsor, monkeypatch):
    """A re-send on the upstream's `retry-after`, or an upstream that keeps the call open, cannot
    run past the deadline the main service's forward outlasts: the caller is never told to pay for
    a call that is still running."""
    sent = []

    async def hang(*args, **kwargs):
        sent.append(1)
        await asyncio.Event().wait()
    monkeypatch.setattr(call_service, "relay", hang)
    monkeypatch.setattr(sponsored_call, "deadline_s", lambda: 0.3, raising=False)
    r = await asyncio.wait_for(free.get(f"/call/{EP}", params=QUERY), 2)
    assert r.status_code == 504, r.text
    assert r.json()["detail"]["error"] == r.headers["X-Treg-Error-Code"] == "sponsored_timeout"
    assert ":free" not in r.text and "price" not in r.text
    assert r.headers["Retry-After"] == "5" and SPONSORED_ID.match(r.headers["X-Treg-Call-Id"])
    assert sent == [1]
    await asyncio.sleep(0.1)
    assert [o for _, _, o in sponsor["finished"]] == [policy.SponsorOutcome.FAILED]
    await _nothing_recorded(await _org_id(clients))


# ---- call errors -----------------------------------------------------------------------------------

async def _hang(*args, **kwargs):
    await asyncio.Event().wait()


async def _boom(*args, **kwargs):
    raise RuntimeError("an unexpected bug")


@pytest.mark.parametrize("failure", ["provider", "deadline", "unexpected"])
async def test_a_failing_sponsored_call_logs_one_call_error_with_its_id_and_writes_no_record(
        clients, free, platform_on, sponsor, monkeypatch, call_error_lines, posthog_events, failure):
    if failure == "provider":
        monkeypatch.setattr(call_service, "relay", _relay_by_provider({"*": [(500, {"error": "down"})] * 3}, []))
    elif failure == "deadline":
        monkeypatch.setattr(call_service, "relay", _hang)
        monkeypatch.setattr(sponsored_call, "deadline_s", lambda: 0.3, raising=False)
    else:
        monkeypatch.setattr(call_service, "relay", _boom)
    r = await asyncio.wait_for(free.get(f"/call/{EP}", params=QUERY), 5)
    assert r.status_code >= 500, r.text
    assert SPONSORED_ID.match(r.headers["X-Treg-Call-Id"])
    [line] = call_error_lines()
    assert (line["call_ref"], line["status"]) == (r.headers["X-Treg-Call-Id"], r.status_code)
    [event] = await posthog_events()
    assert event["properties"]["call_ref"] == line["call_ref"]
    assert event["properties"]["funding"] == "sponsored"
    await _nothing_recorded(await _org_id(clients))


async def test_an_unexpected_exception_answers_in_treg_s_error_shape(
        clients, free, platform_on, sponsor, monkeypatch, call_error_lines):
    monkeypatch.setattr(call_service, "relay", _boom)
    r = await free.get(f"/call/{EP}", params=QUERY)
    assert r.status_code == 500, r.text
    detail = r.json()["detail"]
    assert detail["error"] == r.headers["X-Treg-Error-Code"] == "unexpected_exception" and detail["endpoint_id"] == EP
    [line] = call_error_lines()
    assert (line["kind"], line["org_id"]) == ("unexpected_exception", await _org_id(clients))


async def test_a_refusal_before_the_call_logs_one_call_error_with_its_id(
        clients, free, platform_on, sponsor, call_error_lines):
    r = await free.get(f"/call/{EP}", params=QUERY, headers={FORWARD_HEADER: "not-the-secret"})
    assert r.status_code == 403, r.text
    [line] = call_error_lines()
    assert (line["call_ref"], line["status"]) == (r.headers["X-Treg-Call-Id"], 403)
    assert SPONSORED_ID.match(line["call_ref"])
    await _nothing_recorded(await _org_id(clients))


async def test_a_caller_read_that_fails_is_a_503_with_one_call_error(
        clients, free, platform_on, sponsor, monkeypatch, call_error_lines):
    async def refused(caller):
        raise ConnectionRefusedError("the database refused the connection")
    monkeypatch.setattr("treg.routers.sponsored.read_sponsored_call", refused)
    r = await free.get(f"/call/{EP}", params=QUERY)
    assert r.status_code == 503, r.text
    assert r.json()["detail"]["error"] == "sponsored_unavailable" and r.headers["Retry-After"] == "5"
    [line] = call_error_lines()
    assert (line["call_ref"], line["status"]) == (r.headers["X-Treg-Call-Id"], 503)
    assert SPONSORED_ID.match(line["call_ref"]) and sponsor["asked"] == []
    await _nothing_recorded(await _org_id(clients))


async def test_a_call_cancelled_after_its_settle_still_finishes_failed(sponsor):
    """The settle found a charge, but no caller gets the answer: nothing is counted."""
    grant = policy.SponsorGrant(handle="taken")

    def context():
        return SimpleNamespace(sponsorship=("ask", grant),
                               marketplace=SimpleNamespace(sponsored_charge_micro=EP_MICRO,
                                                           sponsored_cost_micro=EP_MICRO,
                                                           estimate_micro=EP_MICRO))

    async def cut_short():
        try:
            await asyncio.Event().wait()
        finally:
            await sponsored_call.finish(context())
    task = asyncio.create_task(cut_short())
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await sponsored_call.finish(context())
    assert [o for _, _, o in sponsor["finished"]] == [policy.SponsorOutcome.FAILED, policy.SponsorOutcome.SERVED]
    assert sponsor["costs"] == [EP_MICRO, EP_MICRO]


# ---- refusals --------------------------------------------------------------------------------------

@pytest.mark.parametrize(("refusal", "kind"), [
    (policy.SponsorRefusal(429, "Used up for today. They reset at 00:00 UTC.", retry_after_s=3600), "sponsored_refused"),
    (policy.SponsorRefusal(400, "Not open to sponsored calls.", reason="not_eligible"), "sponsored_refused"),
    (policy.SponsorRefusal(403, "Not for this team until it pays once."), "sponsored_refused"),
    (policy.SponsorRefusal(503, "Counting is down.", retry_after_s=5, reason="store_down"), "sponsored_unavailable"),
])
async def test_a_refusal_is_answered_as_written(
        clients, free, platform_on, sponsor, monkeypatch, refusal, kind, posthog_events):
    seen = []
    monkeypatch.setattr(call_service, "relay", _relay_by_provider({"*": []}, seen))
    sponsor["answer"] = refusal
    r = await free.get(f"/call/{EP}", params=QUERY)
    assert r.status_code == refusal.status, r.text
    assert r.json()["detail"] == {"error": kind, "endpoint_id": EP, "message": refusal.message}
    assert r.headers["X-Treg-Error-Code"] == kind
    assert r.headers.get("Retry-After") == (str(refusal.retry_after_s) if refusal.retry_after_s is not None else None)
    assert SPONSORED_ID.match(r.headers["X-Treg-Call-Id"])
    assert seen == [] and sponsor["finished"] == []
    [event] = await posthog_events()
    props = event["properties"]
    assert props["funding"] == "sponsored" and props["failure_kind"] == kind
    assert props["refused_by"] == "sponsor" and props["endpoint_id"] == EP
    assert props.get("sponsor_refusal_reason") == refusal.reason
    if refusal.reason:
        assert refusal.reason not in r.text and refusal.reason not in str(r.headers)
    else:
        assert "sponsor_refusal_reason" not in props
    await _nothing_recorded(await _org_id(clients))


@pytest.mark.parametrize(("status", "scope", "public"), [
    (429, "team", "team"), (429, "endpoint", "endpoint"), (429, "concurrency", "concurrency"),
    (429, "unknown", None), (429, ["team"], None), (403, "team", None), (503, "endpoint", None),
])
async def test_only_public_limits_reach_the_caller_and_call_event(free, platform_on, sponsor, events_on,
                                                                 status, scope, public):
    sponsor["answer"] = policy.SponsorRefusal(status, "Try later.", reason="example_reason", scope=scope)
    r = await free.get(f"/call/{EP}", params=QUERY)
    assert r.status_code == status, r.text
    kind = "sponsored_unavailable" if status == 503 else "sponsored_refused"
    expected = {"error": kind, "endpoint_id": EP, "message": "Try later."}
    if public:
        expected["limit_scope"] = public
    if public in ("endpoint", "team"):
        expected["paid_retry"] = {"endpoint_id": EP}
    assert r.json()["detail"] == expected
    assert "example_reason" not in str(r.headers) and "X-Treg-Limit-Scope" not in r.headers
    [event] = await _flushed(events_on)
    meta = event["input_meta"]
    assert meta["free_stop"] == kind and "example_reason" not in str(meta)
    assert meta.get("free_limit_scope") == public
    assert ("free_limit_scope" in meta) == (public is not None)


@pytest.mark.parametrize("sponsor", [{"endpoints": [EP], "call_max_micro": EP_MICRO - 1}], indirect=True)
async def test_a_request_dearer_than_the_pool_covers_is_refused_before_the_sponsor_is_asked(
        clients, free, platform_on, sponsor, monkeypatch, events_on, posthog_events):
    seen = []
    monkeypatch.setattr(call_service, "relay", _relay_by_provider({"*": []}, seen))
    r = await free.get(f"/call/{EP}", params=QUERY)
    assert r.status_code == 400, r.text
    detail = r.json()["detail"]
    assert r.headers["X-Treg-Error-Code"] == detail["error"] == "sponsored_over_cap"
    assert detail["paid_retry"] == {"endpoint_id": EP}
    [call] = await _flushed(events_on)
    assert call["input_meta"]["free_stop"] == "sponsored_over_cap"
    assert (detail["estimated_cost_usd"], detail["free_call_max_usd"]) == (0.015, 0.014999)
    assert detail["message"] == ("This request can cost $0.015; a free call covers up to $0.014999. "
                                 f"Paid call: `{EP}` without `:free`."), "a flat price has no fewer rows"
    assert seen == [] and sponsor["asked"] == [] and sponsor["finished"] == []
    [event] = await posthog_events()
    assert event["properties"]["failure_kind"] == "sponsored_over_cap"
    await _nothing_recorded(await _org_id(clients))


@pytest.mark.parametrize(("cost", "fits"), [
    ({"type": "per_result", "value": 0.0004}, True),
    ({"type": "per_result", "value": 0.01}, True),
    ({"type": "per_result", "value": 0.001, "call_fee": 0.009}, True),
    ({"type": "per_result", "value": 0.001, "call_fee": 0.01}, False),
    ({"type": "per_result", "value": 0.025}, False),
    ({"type": "per_result", "value": 0.025, "per": 25}, False),
    ({"type": "per_call", "value": 0.001}, False),
    ({"type": "per_success", "value": 0.00176}, False),
])
def test_fewer_rows_help_only_a_per_row_price_whose_smallest_request_fits(cost, fits):
    endpoint = {"provider": "acme", "cost": {**cost, "currency": "USD"}}
    assert sponsored_call.fewer_rows_fit(endpoint, 10_000) is fits


@pytest.mark.parametrize("sponsor", [{"endpoints": [EP], "call_max_micro": EP_MICRO}], indirect=True)
async def test_a_request_the_pool_covers_is_asked_as_before(clients, free, platform_on, sponsor, monkeypatch):
    monkeypatch.setattr(call_service, "relay", _relay_by_provider({"*": [(200, {"organic_results": []})]}, []))
    r = await free.get(f"/call/{EP}", params=QUERY)
    assert r.status_code == 200, r.text
    assert [ctx.endpoint_id for ctx in sponsor["asked"]] == [EP]


@pytest.mark.parametrize("endpoint", [EP, NOT_SPONSORED, "unknown.private-input"])
async def test_sponsored_early_refusal_is_counted_once_without_private_ids(
        clients, free, platform_on, sponsor, posthog_events, endpoint):
    r = await free.get(f"/call/{endpoint}", params=QUERY, headers={"X-Treg-End-User": "private-user"})
    expected = "sponsored_unsupported" if endpoint == EP else "sponsored_not_offered"
    assert r.status_code == 400 and r.json()["detail"]["error"] == expected
    [event] = await posthog_events()
    props = event["properties"]
    assert props["funding"] == "sponsored" and props["failure_kind"] == expected
    assert props["refused_by"] == "request" and props["call_ref"] == r.headers["X-Treg-Call-Id"]
    assert props["endpoint_id"] == (endpoint if endpoint in (EP, NOT_SPONSORED) else None)
    assert props["provider"] == ("serpapi" if props["endpoint_id"] else None)
    assert "private-input" not in str(props) and "private-user" not in str(props)
    assert "sponsor_refusal_reason" not in props


async def test_a_failing_extension_refuses_with_503(clients, free, platform_on, sponsor):
    sponsor["raise"] = RuntimeError("private-rule")
    r = await free.get(f"/call/{EP}", params=QUERY)
    assert r.status_code == 503, r.text
    assert r.json()["detail"]["message"] == policy.SPONSOR_UNAVAILABLE.message
    assert r.headers["Retry-After"] == "5"
    assert "private-rule" not in r.text and sponsor["finished"] == []


async def test_an_endpoint_that_is_not_sponsored_is_a_400(clients, free, platform_on, sponsor):
    r = await free.get(f"/call/{NOT_SPONSORED}", params=QUERY)
    assert r.status_code == 400, r.text
    d = r.json()["detail"]
    assert d["error"] == "sponsored_not_offered"
    assert d["message"] == f"`{NOT_SPONSORED}` has no free calls. Paid call: `{NOT_SPONSORED}` without `:free`."
    assert sponsor["asked"] == []
    await _nothing_recorded(await _org_id(clients))


async def test_a_deployment_with_no_sponsor_says_so(clients, free, platform_on, monkeypatch):
    monkeypatch.setattr(policy, "registry", policy.PolicyRegistry())
    r = await free.get(f"/call/{EP}", params=QUERY)
    assert r.status_code == 400, r.text
    assert r.json()["detail"]["message"] == policy.SPONSOR_NOT_OFFERED.message


@pytest.mark.parametrize("headers", [{"X-Treg-End-User": "u-1"}, {"X-Treg-Meta": "customer=acme"}])
async def test_an_end_user_or_tagged_call_is_a_400(clients, free, platform_on, sponsor, headers):
    r = await free.get(f"/call/{EP}", params=QUERY, headers=headers)
    assert r.status_code == 400, r.text
    assert r.json()["detail"]["error"] == "sponsored_unsupported"
    assert sponsor["asked"] == []


async def test_a_team_deny_rule_still_applies(clients, free, platform_on, sponsor):
    org_id = await _org_id(clients)
    rule = await clients.post(f"/orgs/{org_id}/deny", json={"path_prefix": "/search", "note": "no searches"})
    assert rule.status_code == 200, rule.text
    r = await free.get(f"/call/{EP}", params=QUERY)
    assert r.status_code == 403, r.text
    assert "no searches" in r.json()["detail"] and sponsor["asked"] == []


async def test_a_members_tool_access_still_applies(clients, free, platform_on, sponsor):
    org_id = await _org_id(clients)
    token = crypto.new_token()
    async with session_maker() as db:
        user = User(email="member@x.dev")
        db.add(user)
        await db.flush()
        db.add(Membership(user_id=user.id, org_id=org_id, role="member", token_hash=crypto.hash_token(token),
                          tool_access=["some.other.tool"]))
        await db.commit()
    r = await free.get(f"/call/{EP}", params=QUERY, headers={"X-Treg-Token": token})
    assert r.status_code == 403, r.text
    assert "access" in r.json()["detail"] and sponsor["asked"] == []


async def test_no_overflow_when_treg_account_is_out(clients, free, platform_on, sponsor, monkeypatch):
    """The paid call would go straight to an overflow aggregator; a sponsored one is refused."""
    from treg.application.call import resolve
    monkeypatch.setenv("TREG_OVERFLOW_MODE", "on")
    get_settings.cache_clear()
    monkeypatch.setattr(keyslots, "exhausted", lambda *a, **k: True)
    monkeypatch.setattr(keyslots, "all_exhausted", lambda *a, **k: True)
    monkeypatch.setattr(resolve.overflow_routes_view, "for_endpoint", lambda endpoint_id: True)
    monkeypatch.setattr(resolve.overflow_routes_view, "load", _nothing)
    overflowed = []

    async def maybe_overflow(**kwargs):
        overflowed.append(kwargs["mk"].endpoint_id)
    monkeypatch.setattr(call_service.overflow_cycle, "maybe_overflow", maybe_overflow)
    r = await free.get(f"/call/{EP}", params=QUERY)
    assert r.status_code == 503, r.text
    assert r.json()["detail"]["error"] == "provider_capacity_unavailable"
    assert sponsor["asked"] == [] and overflowed == []
    await clients.get(f"/call/{EP}", params=QUERY)
    assert overflowed == [EP], "the paid call on the same path does overflow"
    get_settings.cache_clear()


async def _nothing() -> None:
    return None


# ---- the paid path ---------------------------------------------------------------------------------

async def test_a_paid_call_is_unchanged_by_a_sponsor(clients, platform_on, sponsor):
    org_id = await _org_id(clients)
    r = await clients.get(f"/call/{EP}", params=QUERY)
    assert r.status_code == 200, r.text
    assert r.headers["X-Treg-Cost-Micro"] == str(EP_MICRO)
    assert re.fullmatch(r"[0-9a-f]{32}", r.headers["X-Treg-Call-Id"])
    assert sponsor["asked"] == [] and sponsor["finished"] == []
    assert await _balance(clients) == 1_000_000 - EP_MICRO
    await audit.drain()
    async with session_maker() as db:
        rows = (await db.execute(select(CallRecord).where(CallRecord.org_id == org_id))).scalars().all()
    assert [row.call_ref for row in rows] == [r.headers["X-Treg-Call-Id"]]


# ---- reviews, marks and feedback ---------------------------------------------------------------------

SF = "sf1_" + "a" * 32


@pytest.mark.parametrize(("path", "body"), [
    ("/reviews", {"call_id": SF, "usefulness": "useful"}),
    ("/marks", {"call_id": SF, "basis": "bounced", "items": [{"verdict": "wrong"}]}),
])
async def test_a_sponsored_call_cannot_be_reviewed(clients, path, body):
    with _statements() as reads:
        r = await clients.post(path, json=body)
    assert r.status_code == 400, r.text
    assert "Sponsored calls (call ids starting sf1_)" in r.json()["detail"]
    assert not [s for s in reads if "callrecord" in s or "ratestore" in s or "ephemeral" in s]


async def test_feedback_keeps_a_sponsored_call_id_without_looking_it_up(clients, platform_on):
    paid = (await clients.get(f"/call/{EP}", params=QUERY)).headers["X-Treg-Call-Id"]
    await audit.drain()
    with _statements() as reads:
        alone = await clients.post("/feedback", json={"category": "quality", "message": "odd", "call_ids": [SF]})
    assert alone.status_code == 201, alone.text
    assert not [s for s in reads if "callrecord" in s or "callcharge" in s or "ledgerentry" in s]
    mixed = await clients.post("/feedback", json={"category": "quality", "message": "odd",
                                                  "call_ids": [SF, paid, "f" * 32]})
    assert mixed.status_code == 201, mixed.text
    async with session_maker() as db:
        rows = {row.id: row for row in (await db.execute(select(Feedback))).scalars()}
    first, second = rows[alone.json()["feedback_id"]], rows[mixed.json()["feedback_id"]]
    assert (first.call_ids, first.verified_call_ids) == ([SF], [])
    assert (second.call_ids, second.verified_call_ids) == ([SF, paid, "f" * 32], [paid])


async def test_mcp_refuses_a_sponsored_call_without_reading_the_caller(monkeypatch):
    def no_grant(*args, **kwargs):
        raise AssertionError("the caller must not be read")
    monkeypatch.setattr(mcp, "_grant", no_grant)
    monkeypatch.setattr(mcp, "_bearer", lambda ctx: "token")
    review = await mcp._review_impl(SF, "useful", None, None)
    mark = await mcp.mark(SF, "bounced", [], None)
    assert review["detail"] == mark["detail"]
    assert review["detail"].startswith("Sponsored calls (call ids starting sf1_) cannot be reviewed")


async def test_large_sponsored_answer_does_not_suggest_call_result():
    """A sponsored call's answer has no stored record, so call_result cannot find it. The large-answer
    hint must not suggest call_result for a sponsored call id (#3261)."""
    large_body = {"data": "x" * 120_000}
    out = {"call_id": SF, "body": large_body}
    response = httpx.Response(200, json=large_body, headers={"X-Treg-Call-Id": SF})
    ctx = SimpleNamespace(headers={"user-agent": "openai-mcp/1"})
    mcp._large_answer_hint(out, response, ctx)
    assert "hint" not in out or "call_result" not in out.get("hint", "")
