"""The sponsored service (`bootstrap_sponsored`): a separate app that serves only `/call/` for the
requests the main service forwards, and a health check.

It trusts a request only when it carries the forward secret, and only then reads the client's
address and ASN from it. It keeps each caller `require_member` answers for, with its team facts, a
minute per credential, and each refusal a few seconds; a slow read is a 503.
"""
from __future__ import annotations

import asyncio
import gc
import json
import re

import pytest
from fastapi import FastAPI, Request
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text, update
from sqlmodel import select

from treg import audit, bootstrap_sponsored, crypto, policy
from treg.application.call import first_free_call
from treg.application.call import service as call_service
from treg.bootstrap_sponsored import create_sponsored_app
from treg.config import get_settings
from treg.infra import db as infra_db
from treg.infra import kv, org_flow_control, process_memory, request_cpu, stack_sample
from treg.infra.db import session_maker
from treg.domain.identity import api_keys
from treg.models import ApiKey, CallRecord, Membership, Org, User
from treg.routers import sponsored as sponsored_routes
from treg.routers.sponsored import CLIENT_ASN_HEADER, CLIENT_IP_HEADER, FORWARD_HEADER

from test_org_concurrency import _upstream, gate  # noqa: F401 - fixture reuse
from test_org_flow_control import NOW as PAUSE_NOW, PAUSED_30_S
from test_sponsored_call import (  # noqa: F401 - fixture reuse
    CLIENT_ASN, CLIENT_IP, EP, EP_MICRO, FORWARD_TOKEN, QUERY, SPONSORED_ID, _org_id, _statements, forwarding, free,
    platform_on, sponsor,
)

_AUTH_TABLES = ("membership", "apikey", "user", "org", "denyrule")


def _auth_reads(reads: list[str]) -> list[str]:
    return [s for s in reads if any(re.search(rf'\b(from|join)\s+"?{table}"?\b', s) for table in _AUTH_TABLES)]


@pytest.fixture
def clock(monkeypatch):
    """The caller cache's clock, moved by hand."""
    now = [1000.0]
    monkeypatch.setattr(sponsored_routes, "_clock", lambda: now[0])
    return now


async def _member(org_id: int, email: str) -> str:
    """A second member of the team and the key it calls with."""
    token = crypto.new_token()
    async with session_maker() as db:
        user = User(email=email)
        db.add(user)
        await db.flush()
        db.add(Membership(user_id=user.id, org_id=org_id, role="member", token_hash=crypto.hash_token(token)))
        await db.commit()
    return token


async def _no_call_record() -> None:
    await audit.drain()
    async with session_maker() as db:
        assert (await db.execute(select(CallRecord))).first() is None


# ---- the app ---------------------------------------------------------------------------------------

def test_it_serves_the_call_route_and_a_health_check_and_nothing_else(forwarding):
    app = create_sponsored_app()
    routes = sorted((sorted(route.methods), route.path) for route in app.routes)
    assert routes == [(["GET"], "/healthz"), (["GET", "POST"], "/call/{rest:path}")]
    assert app.openapi_url is None and app.docs_url is None


def test_it_refuses_to_start_without_the_forward_secret(monkeypatch):
    monkeypatch.delenv("TREG_SPONSORED_FORWARD_TOKEN", raising=False)
    get_settings.cache_clear()
    try:
        with pytest.raises(RuntimeError, match="TREG_SPONSORED_FORWARD_TOKEN is not set"):
            create_sponsored_app()
    finally:
        get_settings.cache_clear()


async def test_its_lifespan_starts_and_stops(clients, forwarding, monkeypatch, capsys):
    trimming = asyncio.Event()

    async def trim() -> None:
        trimming.set()
    monkeypatch.setattr(bootstrap_sponsored, "trim_idle_connections", trim)
    app = create_sponsored_app()
    before = gc.get_freeze_count()
    async with app.router.lifespan_context(app):
        assert gc.get_freeze_count() > before
        assert not app.state.http.is_closed
        await asyncio.wait_for(trimming.wait(), 1)
        assert "event=process_started role=" in capsys.readouterr().err
    assert gc.get_freeze_count() == 0
    assert app.state.http.is_closed


@pytest.mark.parametrize("enabled", [False, True])
async def test_sponsored_worker_diagnostics_follow_the_lifespan(free, monkeypatch, enabled):
    settings = get_settings()
    monkeypatch.setattr(settings, "request_cpu_log", enabled)
    monkeypatch.setattr(settings, "stack_sample_at", "start" if enabled else "")
    monkeypatch.setattr(settings, "stack_sample_s", 17)
    monkeypatch.setattr(settings, "stack_sample_hz", 23)
    workers = {}

    async def report():
        workers["memory"] = asyncio.current_task()
        await asyncio.Event().wait()

    async def sample(at, run_s, hz, *, scope):
        workers[at, run_s, hz, scope] = asyncio.current_task()
        await asyncio.Event().wait()

    monkeypatch.setattr(process_memory, "report", report)
    monkeypatch.setattr(stack_sample, "run", sample)
    loop = asyncio.get_running_loop()
    before = loop.get_task_factory()
    async with free.app.router.lifespan_context(free.app):
        await asyncio.sleep(0)
        assert set(workers) == ({"memory", ("start", 17, 23, "sponsored")} if enabled else {"memory"})
        assert all(not task.done() for task in workers.values())
        if enabled:
            await asyncio.create_task(free.get("/healthz"))
            assert request_cpu._meter.snapshot()["kinds"]["GET /healthz"][0] == 1
        else:
            assert loop.get_task_factory() is before
    assert all(task.cancelled() for task in workers.values())
    assert loop.get_task_factory() is before


@pytest.mark.parametrize(("method", "path", "status"), [
    ("GET", "/orgs", 404), ("GET", "/catalog/search?q=x", 404), ("POST", "/mcp/", 404),
    ("GET", "/catalog/call/" + EP, 404), ("PUT", f"/call/{EP}", 405), ("DELETE", f"/call/{EP}", 405),
])
async def test_any_other_request_is_refused_without_a_record(clients, free, platform_on, sponsor, method, path, status):
    r = await free.request(method, path)
    assert r.status_code == status, r.text
    assert sponsor["asked"] == []
    await _no_call_record()


async def test_the_health_check_needs_no_forwarding_and_reads_nothing(clients, free):
    with _statements() as reads:
        r = await free.get("/healthz", headers={FORWARD_HEADER: ""})
    assert (r.status_code, r.json(), reads) == (200, {"ok": True}, [])


# ---- forwarding ------------------------------------------------------------------------------------

@pytest.mark.parametrize("secret", [None, "", "forward-secreT", FORWARD_TOKEN + "x"])
async def test_a_request_without_the_forward_secret_is_refused_before_anything_is_read(
        clients, free, platform_on, sponsor, secret):
    headers = {FORWARD_HEADER: secret} if secret is not None else {}
    if secret is None:
        del free.headers[FORWARD_HEADER]
    with _statements() as reads:
        r = await free.get(f"/call/{EP}", params=QUERY, headers=headers)
    assert r.status_code == 403, r.text
    assert r.json()["detail"] == "this service answers only requests the main service forwards"
    assert r.headers["X-Treg-Error"] == "1" and SPONSORED_ID.match(r.headers["X-Treg-Call-Id"])
    assert reads == [] and sponsor["asked"] == []
    await _no_call_record()


async def test_the_client_address_and_asn_come_from_the_forward(clients, free, platform_on, sponsor):
    r = await free.get(f"/call/{EP}", params=QUERY, headers={CLIENT_IP_HEADER: "2001:DB8::1"})
    assert r.status_code == 200, r.text
    ctx = sponsor["asked"][-1]
    assert (ctx.client_ip, ctx.client_asn) == ("2001:db8::1", CLIENT_ASN)


@pytest.mark.parametrize(("ip", "asn"), [("not-an-ip", "AS64500"), ("", ""), ("203.0.113.9, 10.0.0.1", "64500 1")])
async def test_a_malformed_address_or_asn_is_unknown(clients, free, platform_on, sponsor, ip, asn):
    r = await free.get(f"/call/{EP}", params=QUERY, headers={CLIENT_IP_HEADER: ip, CLIENT_ASN_HEADER: asn})
    assert r.status_code == 200, r.text
    assert (sponsor["asked"][-1].client_ip, sponsor["asked"][-1].client_asn) == ("", "")


async def test_the_forward_headers_never_reach_the_upstream(clients, free, platform_on, sponsor):
    sent: list[dict] = []
    upstream = FastAPI()

    @upstream.get("/{path:path}")
    async def answer(request: Request) -> dict:
        sent.append({"headers": dict(request.headers), "url": str(request.url)})
        return {"organic_results": [{"title": "coffee"}]}
    free.app.state.http = AsyncClient(transport=ASGITransport(app=upstream))
    r = await free.get(f"/call/{EP}", params=QUERY)
    assert r.status_code == 200, r.text
    [request] = sent
    assert not set(request["headers"]) & {FORWARD_HEADER.lower(), CLIENT_IP_HEADER.lower(),
                                          CLIENT_ASN_HEADER.lower(), "x-treg-token"}
    assert FORWARD_TOKEN not in json.dumps(request)
    await free.app.state.http.aclose()


async def test_the_main_service_ignores_the_forward_headers(clients, forwarding, platform_on, sponsor):
    """A paid call on the main app that carries them, with any value but the forward secret (which
    only a main service sends, so the main service refuses it), is the paid call it always was."""
    r = await clients.get(f"/call/{EP}", params=QUERY, headers={**forwarding, FORWARD_HEADER: "client-chosen"})
    assert r.status_code == 200, r.text
    assert r.headers["X-Treg-Cost-Micro"] == str(EP_MICRO) and not SPONSORED_ID.match(r.headers["X-Treg-Call-Id"])
    assert sponsor["asked"] == []


# ---- the caller cache ------------------------------------------------------------------------------

async def test_a_hit_reads_nothing_and_a_caller_expires_a_minute_after_its_read(clients, free, platform_on, sponsor, clock):
    with _statements() as miss:
        assert (await free.get(f"/call/{EP}", params=QUERY)).status_code == 200
    assert _auth_reads(miss)
    clock[0] += sponsored_routes.KEEP_S / 2
    with _statements() as hit:
        assert (await free.get(f"/call/{EP}", params=QUERY)).status_code == 200
    assert _auth_reads(hit) == []
    clock[0] += sponsored_routes.KEEP_S / 2
    with _statements() as expired:
        assert (await free.get(f"/call/{EP}", params=QUERY)).status_code == 200
    assert _auth_reads(expired)


async def test_concurrent_misses_for_one_credential_share_one_read(clients, free, platform_on, sponsor, monkeypatch):
    reads = []
    real = sponsored_routes.read_sponsored_call

    async def counted(caller):
        reads.append(caller.org_id)
        await asyncio.sleep(0.05)
        return await real(caller)
    monkeypatch.setattr(sponsored_routes, "read_sponsored_call", counted)
    answers = await asyncio.gather(*(free.get(f"/call/{EP}", params=QUERY) for _ in range(5)))
    assert [r.status_code for r in answers] == [200] * 5
    assert len(reads) == 1


@pytest.mark.parametrize(("change", "status", "detail"), [
    (update(User).where(User.email == "tim@superdesign.dev").values(suspended=True), 403, "account suspended"),
    (update(Org).values(suspended=True), 403, "org suspended"),
])
async def test_a_suspension_applies_once_the_caller_expires(clients, free, platform_on, sponsor, clock,
                                                            change, status, detail):
    assert (await free.get(f"/call/{EP}", params=QUERY)).status_code == 200
    async with session_maker() as db:
        await db.execute(change)
        await db.commit()
    assert (await free.get(f"/call/{EP}", params=QUERY)).status_code == 200, "kept for a minute"
    clock[0] += sponsored_routes.KEEP_S
    r = await free.get(f"/call/{EP}", params=QUERY)
    assert (r.status_code, r.json()["detail"]) == (status, detail)
    assert len(sponsor["asked"]) == 2
    await _no_call_record()


PINNED = "dataforseo.google.serp.organic"


async def _pin_away(clients) -> None:
    r = await clients.post(f"/orgs/{await _org_id(clients)}/pins",
                           json={"capability": "google.serp.organic", "provider": "dataforseo"})
    assert r.status_code == 200, r.text


async def test_a_pin_is_read_with_the_caller_and_applies_once_it_expires(clients, free, platform_on, sponsor, clock):
    assert (await free.get(f"/call/{EP}", params=QUERY)).status_code == 200
    await _pin_away(clients)
    assert (await free.get(f"/call/{EP}", params=QUERY)).status_code == 200, "kept for a minute"
    clock[0] += sponsored_routes.KEEP_S
    r = await free.get(f"/call/{EP}", params=QUERY)
    assert r.status_code == 403, r.text
    detail = r.json()["detail"]
    assert (detail["error"], detail["pinned_provider"], detail["use_endpoint"]) == (
        "capability_pinned", "dataforseo", PINNED)
    assert f"call {PINNED} instead" in detail["message"] and ":free" not in detail["message"]
    assert len(sponsor["asked"]) == 2
    await _no_call_record()


async def test_a_pinned_endpoint_that_is_sponsored_is_offered_with_free(clients, free, platform_on, sponsor,
                                                                       monkeypatch):
    await _pin_away(clients)
    pool = policy.SponsorPool(id="pool", endpoints={EP, PINNED})
    monkeypatch.setattr(policy.registry, "sponsor_pool_for",
                        lambda endpoint_id, *, source, route=None: pool if endpoint_id in pool.endpoints else None)
    r = await free.get(f"/call/{EP}", params=QUERY)
    assert r.status_code == 403, r.text
    detail = r.json()["detail"]
    assert detail["error"] == "capability_pinned" and detail["use_endpoint"] == PINNED
    assert f"call {PINNED}:free instead, or {PINNED} at its price" in detail["message"]
    assert sponsor["asked"] == []


async def test_a_revoked_key_is_refused_once_the_caller_expires(clients, free, platform_on, sponsor, clock):
    token = await _member(await _org_id(clients), "agent@x.dev")
    headers = {"X-Treg-Token": token}
    assert (await free.get(f"/call/{EP}", params=QUERY, headers=headers)).status_code == 200
    async with session_maker() as db:
        await db.execute(update(ApiKey).where(ApiKey.key_hash == crypto.hash_token(token))
                         .values(state=api_keys.REVOKED))
        await db.commit()
    assert (await free.get(f"/call/{EP}", params=QUERY, headers=headers)).status_code == 200
    clock[0] += sponsored_routes.KEEP_S
    r = await free.get(f"/call/{EP}", params=QUERY, headers=headers)
    assert r.status_code == 401, r.text
    assert r.headers["X-Treg-Error"] == "1" and SPONSORED_ID.match(r.headers["X-Treg-Call-Id"])
    await _no_call_record()


async def test_a_refusal_is_kept_a_few_seconds_so_a_new_key_soon_works(clients, free, platform_on, sponsor, clock):
    token = crypto.new_token()
    headers = {"X-Treg-Token": token}
    assert (await free.get(f"/call/{EP}", params=QUERY, headers=headers)).status_code == 401
    with _statements() as again:
        assert (await free.get(f"/call/{EP}", params=QUERY, headers=headers)).status_code == 401
    assert again == [], "a refused credential is not read again at once"
    async with session_maker() as db:
        user = User(email="new@x.dev")
        db.add(user)
        await db.flush()
        db.add(Membership(user_id=user.id, org_id=await _org_id(clients), role="member",
                          token_hash=crypto.hash_token(token)))
        await db.commit()
    clock[0] += sponsored_routes.KEEP_REFUSAL_S
    assert (await free.get(f"/call/{EP}", params=QUERY, headers=headers)).status_code == 200
    await _no_call_record()


async def test_the_caches_are_bounded_and_refusals_never_push_a_caller_out(
        clients, free, platform_on, sponsor, monkeypatch):
    monkeypatch.setattr(sponsored_routes, "MAX_CALLERS", 2)
    monkeypatch.setattr(sponsored_routes, "MAX_REFUSALS", 2)
    org_id = await _org_id(clients)
    first, second = await _member(org_id, "a@x.dev"), await _member(org_id, "b@x.dev")
    owner = free.headers["X-Treg-Token"]
    for token in (owner, first, *(crypto.new_token() for _ in range(5))):
        await free.get(f"/call/{EP}", params=QUERY, headers={"X-Treg-Token": token})
    callers = free.app.state.sponsored_callers
    assert (len(callers._known), len(callers._refused)) == (2, 2)
    with _statements() as kept:
        assert (await free.get(f"/call/{EP}", params=QUERY)).status_code == 200
    assert _auth_reads(kept) == []
    await free.get(f"/call/{EP}", params=QUERY, headers={"X-Treg-Token": second})
    with _statements() as evicted:
        assert (await free.get(f"/call/{EP}", params=QUERY, headers={"X-Treg-Token": first})).status_code == 200
    assert _auth_reads(evicted), "the least recently used caller made room"


async def test_the_cache_keeps_no_credential(clients, free, platform_on, sponsor):
    assert (await free.get(f"/call/{EP}", params=QUERY)).status_code == 200
    token = free.headers["X-Treg-Token"]
    callers = free.app.state.sponsored_callers
    assert all(token.encode() not in key for key in callers._known) and len(callers._known) == 1


async def test_a_slow_read_is_a_503_and_keeps_nothing(clients, free, platform_on, sponsor, monkeypatch):
    monkeypatch.setattr(sponsored_routes, "READ_TIMEOUT_S", 0.05)

    async def slow(caller):
        await asyncio.sleep(1)
    monkeypatch.setattr(sponsored_routes, "read_sponsored_call", slow)
    r = await free.get(f"/call/{EP}", params=QUERY)
    assert r.status_code == 503, r.text
    assert r.json()["detail"]["error"] == "sponsored_unavailable" and r.headers["Retry-After"] == "5"
    assert r.json()["detail"]["message"].endswith("Try again in 5 seconds.")
    assert sponsor["asked"] == [] and not free.app.state.sponsored_callers._known
    await _no_call_record()


# ---- the shared key-value store --------------------------------------------------------------------

class _Recording:
    """The in-process store, recording which of its methods a call used."""

    def __init__(self) -> None:
        self.inner, self.used = kv.LocalStore(), []

    def __getattr__(self, name):
        self.used.append(name)
        return getattr(self.inner, name)


async def test_a_sponsored_call_uses_no_team_state_in_the_shared_store_but_the_pause(
        clients, free, platform_on, sponsor, monkeypatch):
    for name, value in {"TREG_KV_URL": "redis://kv.invalid:6379", "TREG_ROUTE_RULES_ENABLED": "true",
                        "TREG_ORG_FLOW_CONTROL_ENABLED": "true", "TREG_EMPTY_BALANCE_MARK_S": "30"}.items():
        monkeypatch.setenv(name, value)
    get_settings.cache_clear()
    store = _Recording()
    monkeypatch.setattr(kv, "_store", store)
    assert (await free.get(f"/call/{EP}", params=QUERY)).status_code == 200
    assert "read_org_flow_control" in store.used, store.used
    assert set(store.used) <= {"read_route_rules", "read_org_flow_control"}, store.used
    get_settings.cache_clear()


async def test_an_operator_pause_refuses_a_sponsored_call_before_the_sponsor_is_asked(
        clients, free, platform_on, sponsor, gate, monkeypatch):
    """The pause is the operator's switch for a team in an incident, whoever pays for its calls."""
    org_id, store = await _org_id(clients), gate[1]
    monkeypatch.setattr(org_flow_control, "_utcnow", lambda: PAUSE_NOW)
    seen = _upstream(monkeypatch)
    assert (await free.get(f"/call/{EP}", params=QUERY)).status_code == 200
    store.publish(org_id, None, 7, pause_until=PAUSED_30_S)
    with _statements() as reads:
        r = await free.get(f"/call/{EP}", params=QUERY)
    assert r.status_code == 429, r.text
    assert r.headers["Retry-After"] == "30"
    assert r.json()["detail"] == r.json()["detail"] | {
        "error": "org_traffic_paused", "retry_after_s": 30, "config_version": 7}
    assert r.headers["X-Treg-Error"] == "1" and SPONSORED_ID.match(r.headers["X-Treg-Call-Id"])
    assert len(sponsor["asked"]) == len(seen) == 1 and store.reads == 2
    assert reads == [], "a known caller is refused on the shared store's pause alone"
    await _no_call_record()
    store.publish(org_id, None, 8, pause_until=None)
    assert (await free.get(f"/call/{EP}", params=QUERY)).status_code == 200


async def test_the_teams_published_concurrency_and_rate_limits_do_not_apply(
        clients, free, platform_on, sponsor, gate, monkeypatch):
    """Those are the extension's to apply on this path (`sponsor_admission`)."""
    org_id, store = await _org_id(clients), gate[1]
    store.publish(org_id, 1, 7, rate={"rps": 0.5, "burst": 1})
    store.admit_result = kv.OrgAdmissionResult("rate_limited", retry_after_s=3)
    _upstream(monkeypatch)
    for _ in range(3):
        assert (await free.get(f"/call/{EP}", params=QUERY)).status_code == 200
    assert store.admissions == [] and store.acquires == 0 and store.reads == 1
    assert len(sponsor["asked"]) == 3


# ---- the database ----------------------------------------------------------------------------------

async def test_the_application_name_reaches_every_connection(monkeypatch):
    url = get_settings().database_url
    if url.startswith("sqlite"):
        pytest.skip("application_name is a PostgreSQL connection parameter")
    monkeypatch.setenv("TREG_DATABASE_APPLICATION_NAME", "treg-sponsored-test")
    get_settings.cache_clear()
    try:
        for pool, expect in (("api", "off"), ("read", "on")):
            engine = infra_db._new_engine(pool, url)
            try:
                async with engine.connect() as connection:
                    row = (await connection.execute(text(
                        "SELECT current_setting('application_name'), current_setting('default_transaction_read_only')"
                    ))).one()
            finally:
                await engine.dispose()
            assert tuple(row) == (f"treg-sponsored-test:{pool}", expect)
    finally:
        get_settings.cache_clear()


async def test_without_the_setting_the_application_name_is_treg():
    url = get_settings().database_url
    if url.startswith("sqlite"):
        pytest.skip("application_name is a PostgreSQL connection parameter")
    engine = infra_db._new_engine("api", url)
    try:
        async with engine.connect() as connection:
            name = (await connection.execute(text("SELECT current_setting('application_name')"))).scalar_one()
    finally:
        await engine.dispose()
    assert name == "treg:api"


async def test_a_pool_through_the_pooler_sends_the_service_name_alone():
    if "background" not in infra_db._pooler_urls:
        pytest.skip("requires a PgBouncer via TREG_TEST_POOLER_URL")
    async with infra_db._background_engine.connect() as connection:
        name = (await connection.execute(text("SELECT current_setting('application_name')"))).scalar_one()
    assert name == "treg"


# ---- the caller cache and the MCP OAuth bridge -----------------------------------------------------

async def _bridge(clients, ttl: int, *, team: str | None = None) -> dict:
    """The headers of a call as the team MCP makes it for an OAuth connection: a short-lived identity
    token minted for this one call (`mcp._grant`) at the user's current token version, and
    the team the consent chose."""
    from treg.domain.identity import session as identity_session
    async with session_maker() as db:
        user = (await db.execute(select(User).order_by(User.id).limit(1))).scalar_one()
        slug = team or (await db.execute(select(Org.slug).order_by(Org.id).limit(1))).scalar_one()
    return {"X-Treg-Token": identity_session.make_identity(user.id, token_version=user.token_version, ttl=ttl),
            "X-Treg-Org": slug}


async def test_each_call_of_one_oauth_connection_is_the_same_cached_caller(clients, free, platform_on, sponsor):
    first, second = await _bridge(clients, 120), await _bridge(clients, 121)
    assert first["X-Treg-Token"] != second["X-Treg-Token"]
    with _statements() as miss:
        assert (await free.get(f"/call/{EP}", params=QUERY, headers=first)).status_code == 200
    assert _auth_reads(miss)
    await first_free_call.drain()
    with _statements() as hit:
        assert (await free.get(f"/call/{EP}", params=QUERY, headers=second)).status_code == 200
    assert hit == []


async def test_a_bridge_token_of_a_new_token_version_or_another_team_is_read_again(clients, free, platform_on, sponsor):
    assert (await free.get(f"/call/{EP}", params=QUERY, headers=await _bridge(clients, 120))).status_code == 200
    created = await clients.post("/orgs", json={"name": "Other team"})
    assert created.status_code == 200, created.text
    other = next(o for o in (await clients.get("/orgs")).json() if o["name"] == "Other team")
    with _statements() as team:
        r = await free.get(f"/call/{EP}", params=QUERY, headers=await _bridge(clients, 121, team=other["slug"]))
    assert r.status_code == 200 and _auth_reads(team)
    assert sponsor["asked"][-1].org_id == other["org_id"]
    async with session_maker() as db:
        await db.execute(update(User).values(token_version=User.token_version + 1))
        await db.commit()
    with _statements() as revoked:
        assert (await free.get(f"/call/{EP}", params=QUERY, headers=await _bridge(clients, 122))).status_code == 200
    assert _auth_reads(revoked)


async def test_an_expired_bridge_token_never_gets_the_cached_caller(clients, free, platform_on, sponsor):
    assert (await free.get(f"/call/{EP}", params=QUERY, headers=await _bridge(clients, 120))).status_code == 200
    r = await free.get(f"/call/{EP}", params=QUERY, headers=await _bridge(clients, -1))
    assert r.status_code == 401, r.text


# ---- shutdown ----------------------------------------------------------------------------------------

async def test_a_shutdown_waits_for_the_finish_of_a_call_it_cancelled(clients, free, platform_on, monkeypatch):
    """A deploy's graceful timeout cancels a call still waiting on its upstream, then runs the
    lifespan shutdown. The call starts its finish only after its own cleanup, so during the shutdown,
    and the extension's finish takes a while: the shutdown returns only once it has run, once."""
    finished: list[policy.SponsorOutcome] = []

    async def admission(ctx):
        return policy.SponsorGrant(handle="taken")

    async def finish(ctx, grant, outcome):
        await asyncio.sleep(0.05)
        finished.append(outcome)

    async def balance(ctx):
        return {}
    extension = policy.PolicyRegistry()
    extension.on_sponsor(pools=[policy.SponsorPool(id="house", endpoints=[EP])],
                         admission=admission, finish=finish, balance=balance)
    monkeypatch.setattr(policy, "registry", extension)
    sent = asyncio.Event()

    async def hang(*args, **kwargs):
        sent.set()
        await asyncio.Event().wait()
    monkeypatch.setattr(call_service, "relay", hang)
    async with free.app.router.lifespan_context(free.app):
        call = asyncio.create_task(free.get(f"/call/{EP}", params=QUERY))
        await asyncio.wait_for(sent.wait(), 5)
        call.cancel()
    assert finished == [policy.SponsorOutcome.FAILED]
    with pytest.raises(asyncio.CancelledError):
        await call
    await asyncio.sleep(0.1)
    assert finished == [policy.SponsorOutcome.FAILED]
