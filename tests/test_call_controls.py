"""Every (team-level control, entry) pair of `application/call/controls.py`, through the real entry.

Each pair runs in phases. `baseline` sets up what the control needs without setting it: nothing is
refused (an opt-out's behavior does happen). `before` sets the control before the call: an `ENFORCE`
cell is refused by it, a `SKIP` cell is not, a `PARENT` cell's parent is (and no child is). `at_child`
(entries that run under another call) sets it only as the first call of the entry starts, on the
state that call reads: an `ENFORCE` child is refused by it, a `PARENT` or `SKIP` child is not. A pair
missing from the table fails."""
from __future__ import annotations

import asyncio
import dataclasses
import itertools
import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import timedelta
from enum import Enum

import httpx
import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import update
from sqlmodel import select

from treg import policy, ratestore
from treg.api import app as registry_app
from treg.application import arena, provider_resources
from treg.application.call import controls
from treg.application.call import overflow as overflow_cycle
from treg.application.call import service as call_service
from treg.application.call.controls import Cell, Control, Entry
from treg.application.call.types import CallFailure, UpstreamResponse
from treg.bootstrap_sponsored import create_sponsored_app
from treg.config import get_settings
from treg.domain import money
from treg.domain.capacity.policy import LatestState
from treg.domain.capacity.routes_view import view as routes_view
from treg.domain.capacity.sweep import STATE_NS
from treg.domain.capacity.view import view as capacity_view
from treg.infra import kv, org_endpoint_quota, org_flow_control
from treg.infra.db import session_maker
from treg.models import EndUser, EnterpriseSSO, HubTool, Membership, Org, OverflowRoute, TagBudget, User
from treg.application.call import run as call_run
from treg.timeutil import utcnow_naive

from conftest import unproven_member
from test_mcp_directory import _call_tool, paired_mcp_session
from test_org_concurrency import gate  # noqa: F401 - fixture
from test_org_flow_control import NOW as PAUSE_NOW, PAUSED_30_S

EP = "hunter.people.email.find"
ROUTED = "treg.people.email.find"
RESOURCE_EP = "fishaudio.voices.list"
NAME = {"full_name": "Patrick Collison", "domain": "stripe.com"}
HIT = {"data": {"email": "p@stripe.com", "score": 90, "verification": {"status": "valid"}}}
VOICES = {"total": 1, "has_more": False, "items": [{"_id": "v1", "title": "Voice"}]}

ROOTS = (Entry.HTTP, Entry.MCP, Entry.SPONSORED)
# How `execute_call` sees each entry's own calls (`controls.entry_of`).
SEEN_AS = {Entry.MCP: Entry.HTTP, Entry.ARENA_LEG: Entry.HTTP, Entry.PROVIDER_RESOURCES: Entry.HTTP}


class Provider:
    """Hunter on treg's key answers a hit; the team's own key answers `own_status`."""

    def __init__(self) -> None:
        self.own_status = 200

    async def relay(self, request, upstream_url, tool, secrets, client, drop_params=None,
                    force_identity=False, before_outbound=None, **_):
        if before_outbound is not None:
            await before_outbound()
        on_treg = any("platform_setting" in b for b in tool.bindings or [])
        status, doc = (200, HIT) if on_treg or self.own_status == 200 else (self.own_status, {"errors": ["no"]})
        if "fish.audio" in upstream_url:
            status, doc = 200, VOICES
        payload = json.dumps(doc).encode()

        async def _stream():
            yield payload

        async def _close():
            return None
        return UpstreamResponse(status, ((b"content-type", b"application/json"),), _stream(), _close)


@dataclass
class Call:
    entry: Entry
    ref: str
    kind: str | None
    served_via: str | None


@dataclass
class Outcome:
    status: int
    code: str | None


@dataclass
class Env:
    owner: AsyncClient
    member: AsyncClient
    token: str
    org_id: int
    provider: Provider
    gate: tuple
    monkeypatch: pytest.MonkeyPatch
    user_id: int = 0
    member_id: int = 0
    hub_tool: str | None = None
    admission_says: policy.CallDecision = policy.CallDecision.ALLOW
    headers: dict = field(default_factory=dict)
    calls: list[Call] = field(default_factory=list)
    cache_outcome: dict[str, str] = field(default_factory=dict)
    # Set for the `at_child` phase: the entry whose first call sets the control, and whether it did.
    at_child: Entry | None = None
    fired: bool = False
    refuse: Callable | None = None


@pytest.fixture
async def env(clients, gate, monkeypatch):
    for name in ("HUNTER", "TOMBA", "FISHAUDIO"):
        monkeypatch.setenv(f"TREG_PLATFORM_KEY_{name}", f"PLATFORM-{name}-KEY")
    monkeypatch.setenv("TREG_PLATFORM_PROVIDERS", "hunter,tomba,fishaudio")
    monkeypatch.setenv("TREG_HUB_ENABLED", "1")
    monkeypatch.setenv("TREG_SPONSORED_FORWARD_URL", "http://sponsored.internal")
    monkeypatch.setenv("TREG_SPONSORED_FORWARD_TOKEN", "forward-secret-for-tests")
    get_settings.cache_clear()
    settings = get_settings()
    monkeypatch.setattr(settings, "org_flow_control_enabled", True)
    monkeypatch.setattr(settings, "org_flow_control_refresh_s", 2)
    provider = Provider()
    monkeypatch.setattr(call_service, "relay", provider.relay)
    sponsored = create_sponsored_app()
    sponsored.state.http = registry_app.state.http
    monkeypatch.setattr(registry_app.state, "sponsored_forward",
                        AsyncClient(transport=ASGITransport(app=sponsored)), raising=False)
    org = (await clients.get("/orgs")).json()[0]
    async with session_maker() as db:
        await money.grant(db, org["org_id"], amount_micro=10_000_000, kind="promotional")
        await db.commit()
    who = await unproven_member(clients, "member@example.com")
    member = AsyncClient(transport=ASGITransport(app=registry_app), base_url="http://registry",
                         headers={"X-Treg-Token": who["token"]})
    state = Env(owner=clients, member=member, token=who["token"], org_id=org["org_id"], provider=provider,
                gate=gate, monkeypatch=monkeypatch)
    async with session_maker() as db:
        user = (await db.execute(select(User).where(User.email == "member@example.com"))).scalar_one()
        state.user_id = user.id
        state.member_id = (await db.execute(select(Membership.id).where(
            Membership.user_id == user.id, Membership.org_id == state.org_id))).scalar_one()

    real_execute = call_service.execute_call

    async def spied(context, client):
        entry = controls.entry_of(context.input)
        if state.at_child is entry and not state.fired:
            state.fired = True
            context = await state.refuse(state, context)
        try:
            response = await real_execute(context, client)
        except CallFailure as exc:
            state.calls.append(Call(entry, context.call_ref, exc.kind, None))
            raise
        via = dict((k.decode().lower(), v.decode()) for k, v in response.raw_headers).get("x-treg-served-via")
        state.calls.append(Call(entry, context.call_ref, None, via))
        return response
    for module in (call_service, call_run, provider_resources):
        monkeypatch.setattr(module, "execute_call", spied)

    def capture(who, event, props, **_):
        if event == "tool_called" and props.get("call_ref"):
            state.cache_outcome[props["call_ref"]] = props.get("cache_outcome")
    monkeypatch.setattr(call_service.analytics, "capture", capture)

    async def admission(ctx):
        return state.admission_says

    async def sponsor_admission(ctx):
        return policy.SponsorGrant(handle="taken")

    async def finish(ctx, grant, outcome):
        return None

    async def balance(ctx):
        return {}
    registry = policy.PolicyRegistry()
    registry.on_call_admission(admission)
    registry.on_sponsor(pools=[policy.SponsorPool(id="house", endpoints=[EP])],
                        admission=sponsor_admission, finish=finish, balance=balance)
    monkeypatch.setattr(policy, "registry", registry)
    try:
        yield state
    finally:
        await member.aclose()
        await arena.shutdown()
        get_settings.cache_clear()


def _code_of(r: httpx.Response) -> str | None:
    if r.status_code < 400:
        return None
    if code := r.headers.get("x-treg-error-code"):
        return code
    try:
        detail = r.json().get("detail")
    except ValueError:
        return None
    return detail.get("error") if isinstance(detail, dict) else detail


# ---- the entries -------------------------------------------------------------------------------

async def _http(env: Env) -> Outcome:
    r = await env.member.get(f"/call/{EP}", params=NAME, headers=env.headers)
    return Outcome(r.status_code, _code_of(r))


async def _mcp(env: Env) -> Outcome:
    async with paired_mcp_session() as client:
        out = await _call_tool(client, "call", {"endpoint_id": EP, "params": NAME}, env.token,
                               env.headers, path="/mcp/")
    detail = out.get("body", {}).get("detail") if isinstance(out.get("body"), dict) else None
    status = out.get("status") or 401
    code = (detail.get("error") if isinstance(detail, dict) else detail) or out.get("error_code") or out.get("error")
    return Outcome(status, code if status >= 400 else None)


async def _sponsored(env: Env) -> Outcome:
    r = await env.member.get(f"/call/{EP}:free", params=NAME, headers=env.headers)
    return Outcome(r.status_code, _code_of(r))


async def _routed(env: Env) -> Outcome:
    r = await env.member.post(f"/call/{ROUTED}", json=NAME, headers={"X-Treg-Route-Prefer": "hunter", **env.headers})
    return Outcome(r.status_code, _code_of(r))


async def _hub(env: Env) -> Outcome:
    r = await env.member.post(f"/call/{env.hub_tool}", json=NAME, headers=env.headers)
    return Outcome(r.status_code, _code_of(r))


async def _arena(env: Env) -> Outcome:
    r = await env.member.post("/arena/plans", json={"capability": "people.email.find", "identity": NAME,
                                                    "mode": "compare", "providers": ["hunter"],
                                                    "max_cost_micro": 1_000_000}, headers=env.headers)
    if r.status_code != 200:
        return Outcome(r.status_code, _code_of(r))
    run_id = r.json()["id"]
    r = await env.member.post(f"/arena/runs/{run_id}/start", headers=env.headers)
    if r.status_code >= 400:
        return Outcome(r.status_code, _code_of(r))
    if task := arena._owners.get(run_id):
        await asyncio.wait_for(asyncio.shield(task), 15)
    return Outcome(200, None)


async def _resources(env: Env) -> Outcome:
    r = await env.member.get(f"/orgs/{env.org_id}/provider-resources",
                             params={"provider": "fishaudio", "kind": "voice"}, headers=env.headers)
    return Outcome(r.status_code, _code_of(r))


RUN = {Entry.HTTP: _http, Entry.MCP: _mcp, Entry.SPONSORED: _sponsored, Entry.ROUTED_CHILD: _routed,
       Entry.OWN_KEY_FALLBACK: _http, Entry.HUB_STEP: _hub, Entry.ARENA_LEG: _arena,
       Entry.PROVIDER_RESOURCES: _resources}


async def _own_key(env: Env, provider: str) -> None:
    if await _has_secret(env, provider):
        return
    r = await env.owner.post("/secrets", json={"name": provider, "value": f"own-{provider}-key"})
    assert r.status_code in (200, 201), r.text


async def _publish_hub_tool(env: Env) -> None:
    manifest = {"name": "email-of", "summary": "The work email of a person.",
                "inputs": {"full_name": {"type": "string", "example": "Patrick Collison"},
                           "domain": {"type": "string", "example": "stripe.com"}},
                "uses": [EP],
                "steps": [{"name": "find", "call": EP,
                           "input": {"full_name": "$input.full_name", "domain": "$input.domain"}}],
                "output": {"email": "$find.data.email"}, "price_usd": 0.01}
    r = await env.owner.post("/hub/tools", json={"manifest": manifest, "readme": "x",
                                                 "check": {"inputs": NAME, "fields": ["email"]}})
    assert r.status_code in (200, 201), r.text
    env.hub_tool = r.json()["tool_id"]
    await _set(HubTool, HubTool.tool_id == env.hub_tool, status="live")


async def _fall_back(env: Env) -> None:
    await _own_key(env, "hunter")
    env.provider.own_status = 401


PREPARE: dict[Entry, Callable[[Env], Awaitable[None]]] = {
    Entry.OWN_KEY_FALLBACK: _fall_back,
    Entry.HUB_STEP: _publish_hub_tool,
    Entry.PROVIDER_RESOURCES: lambda env: _own_key(env, "fishaudio"),
}


# ---- the controls ------------------------------------------------------------------------------

async def _set(model, where, **values) -> None:
    async with session_maker() as db:
        await db.execute(update(model).where(where).values(**values))
        await db.commit()


async def _add(*rows) -> None:
    async with session_maker() as db:
        db.add_all(rows)
        await db.commit()


def _snapshot(context, *, org=None, membership=None):
    """`context` reading `org`/`membership` changes on its caller: the state a call already in flight
    reads, for the `at_child` phase."""
    if context is None:
        return None
    caller = context.input.caller
    caller = dataclasses.replace(
        caller, org=dataclasses.replace(caller.org, **(org or {})),
        membership=dataclasses.replace(caller.membership, **(membership or {})))
    return dataclasses.replace(context, input=dataclasses.replace(context.input, caller=caller))


class Unreachable(Exception):
    """The control cannot be set for this entry; the message says why."""


async def _nothing(env: Env, context=None):
    return context


@dataclass
class Spec:
    refuse: Callable                       # (env, context or None) -> context: sets the control
    codes: tuple[str, ...] = ()            # what a refusal by it says (an error code or its message)
    prime: Callable = _nothing             # (env) -> None: what it needs, without setting it
    # An opt-out: did the behavior it stops happen on this entry's calls.
    happened: Callable[[Env, Entry], bool] | None = None


async def _pause(env, context=None):
    env.monkeypatch.setattr(org_flow_control, "_utcnow", lambda: PAUSE_NOW)
    env.gate[1].publish(env.org_id, None, 7, pause_until=PAUSED_30_S)
    return context


async def _busy(env, context=None):
    env.gate[1].publish(env.org_id, 1, 7)
    env.gate[1].acquire_result = "busy"
    env.gate[1].admit_result = kv.OrgAdmissionResult("busy", retry_after_s=1)
    return context


async def _rate_limited(env, context=None):
    env.gate[1].publish(env.org_id, None, 7, rate={"rps": 1, "burst": 1})
    env.gate[1].admit_result = kv.OrgAdmissionResult("rate_limited", retry_after_s=1)
    return context


async def _suspend_org(env, context=None):
    await _set(Org, Org.id == env.org_id, suspended=True)
    return context


async def _move_to_gateway(env, context=None):
    await _set(Org, Org.id == env.org_id, on_gateway=True)
    return _snapshot(context, org={"on_gateway": True})


async def _suspend_user(env, context=None):
    await _set(User, User.id == env.user_id, suspended=True)
    return context


async def _require_sso(env, context=None):
    await _add(EnterpriseSSO(org_id=env.org_id, subscription_status="active", enforced=True))
    return context


async def _has_secret(env, name) -> bool:
    return any(s.get("name") == name for s in (await env.owner.get("/secrets")).json())


async def _no_tool_access(env, context=None):
    await _set(Membership, Membership.id == env.member_id, tool_access=["nothing-here"])
    return _snapshot(context, membership={"tool_access": ["nothing-here"]})


async def _deny(env, context=None):
    r = await env.owner.post(f"/orgs/{env.org_id}/deny",
                             json={"host": "api.fish.audio" if _reads(env) else "api.hunter.io"})
    assert r.status_code == 200, r.text
    return context


def _reads(env) -> bool:
    return env.headers.get("x-test-entry") == Entry.PROVIDER_RESOURCES.value


async def _cap_prime(env):
    await _set(Membership, Membership.id == env.member_id, daily_call_cap=100)


async def _cap_used(env, context=None):
    await _set(Membership, Membership.id == env.member_id, calls_today=100,
               calls_today_day=utcnow_naive().date())
    return context


async def _pin(env, context=None):
    capability, provider = (("voice-gen.private-voices.list", "elevenlabs") if _reads(env)
                            else ("people.email.find", "tomba"))
    r = await env.owner.post(f"/orgs/{env.org_id}/pins", json={"capability": capability, "provider": provider})
    if r.status_code == 422:
        raise Unreachable(r.text)
    assert r.status_code == 200, r.text
    return context


async def _quota_spent(env, context=None):
    env.monkeypatch.setattr(get_settings(), "org_endpoint_quota_enabled", True)

    async def admit(org_id, endpoint_id):
        return "exhausted"

    async def admit_many(targets):
        return "exhausted", targets[0]
    env.monkeypatch.setattr(org_endpoint_quota, "admit", admit)
    env.monkeypatch.setattr(org_endpoint_quota, "admit_many", admit_many)
    return context


async def _admission_denies(env, context=None):
    env.admission_says = policy.CallDecision.DENY
    return context


async def _end_user_prime(env):
    await _set(Org, Org.id == env.org_id, end_users_enabled=True, end_user_calls_per_day=5)
    await _add(EndUser(org_id=env.org_id, external_id="cust-1"))
    env.headers["X-Treg-End-User"] = "cust-1"


async def _end_user_spent(env, context=None):
    await _set(Org, Org.id == env.org_id, end_user_calls_per_day=0)
    return _snapshot(context, org={"end_user_calls_per_day": 0})


async def _tags_prime(env):
    await _set(Membership, Membership.id == env.member_id, pinned_tags={"customer": "cust_a"})


async def _tag_blocked(env, context=None):
    async with session_maker() as db:
        row = (await db.execute(select(TagBudget).where(
            TagBudget.org_id == env.org_id, TagBudget.dim == "customer", TagBudget.val == "cust_a"))).scalar_one_or_none()
        row = row or TagBudget(org_id=env.org_id, dim="customer", val="cust_a")
        row.status, row.auto = "blocked", False
        db.add(row)
        await db.commit()
    return context


async def _overflow_prime(env):
    settings = get_settings()
    env.monkeypatch.setattr(settings, "overflow_mode", "on")
    env.monkeypatch.setattr(settings, "overflow_key_orthogonal", "ORTH-KEY")
    now = utcnow_naive()
    async with session_maker() as db:
        await ratestore.kv_put(db, STATE_NS, "hunter", LatestState(
            "hunter", 0.0, "USD", now, "exact", exhausted_until=now + timedelta(hours=1),
            health="exhausted").to_json(), ttl_s=3600)
        db.add(OverflowRoute(endpoint_id=EP, aggregator="orthogonal", provider="hunter", method="GET",
                             path="/email-finder", agg_slug="hunter", agg_path="/email-finder",
                             agg_price_micro=3_000, agg_unit="call", ratio=1.0, enabled=True,
                             last_verified_at=now))
        await db.commit()
    routes_view.invalidate()
    capacity_view.invalidate()

    async def send(client, req):
        return httpx.Response(200, json={"success": True, "data": HIT, "priceCents": 0.3},
                              request=httpx.Request(req.method, req.url))
    env.monkeypatch.setattr(overflow_cycle, "_send", send)


async def _no_overflow(env, context=None):
    await _set(Org, Org.id == env.org_id, platform_overflow_disabled=True)
    return _snapshot(context, org={"platform_overflow_disabled": True})


async def _no_fallback(env, context=None):
    await _set(Org, Org.id == env.org_id, own_key_fallback_disabled=True)
    return _snapshot(context, org={"own_key_fallback_disabled": True})


async def _archive_prime(env):
    env.monkeypatch.setattr(get_settings(), "archive_mode", "shadow")


async def _no_archive(env, context=None):
    now = utcnow_naive()
    await _set(Org, Org.id == env.org_id, archive_opt_out_at=now)
    return _snapshot(context, org={"archive_opt_out_at": now})


def _own_calls(env: Env, entry: Entry) -> list[Call]:
    return [c for c in env.calls if c.entry is SEEN_AS.get(entry, entry)]


def _overflowed(env: Env, entry: Entry) -> bool:
    return any((c.served_via or "").startswith("overflow:") for c in _own_calls(env, entry))


def _fell_back(env: Env, entry: Entry) -> bool:
    children = [c for c in env.calls if c.entry is Entry.OWN_KEY_FALLBACK]
    if entry is Entry.OWN_KEY_FALLBACK:
        return any(c.kind is None for c in children)
    refs = {c.ref for c in _own_calls(env, entry)}
    return any(c.ref.removesuffix(":fallback") in refs for c in children)


def _archived(env: Env, entry: Entry) -> bool:
    return any(env.cache_outcome.get(c.ref) not in (None, "org_opt_out", "sponsored", "end_user")
               for c in _own_calls(env, entry))


SPECS: dict[Control, Spec] = {
    Control.ORG_PAUSE: Spec(_pause, ("org_traffic_paused",)),
    Control.ORG_CONCURRENCY: Spec(_busy, ("org_concurrency_limit",)),
    Control.ORG_RATE: Spec(_rate_limited, ("org_rate_limit",)),
    Control.SUSPENDED_ORG: Spec(_suspend_org, ("org suspended",)),
    Control.ON_GATEWAY: Spec(_move_to_gateway, ("team_on_gateway",)),
    # The MCP session refuses a suspended account's token as it refuses any token it cannot use.
    Control.SUSPENDED_USER: Spec(_suspend_user, ("account suspended", "not signed in, or this token is invalid")),
    Control.SSO_REQUIRED: Spec(_require_sso, ("sign in through this team's SSO",)),
    Control.TOOL_ACCESS: Spec(_no_tool_access, ("tool_access_denied", "you don't have access to the tool")),
    Control.DENY_RULES: Spec(_deny, ("policy_denied", "blocked by a policy rule")),
    Control.MEMBER_DAILY_CAP: Spec(_cap_used, ("daily_cap_reached", "daily usage limit reached"), prime=_cap_prime),
    Control.CAPABILITY_PIN: Spec(_pin, ("capability_pinned",)),
    Control.ORG_ENDPOINT_QUOTA: Spec(_quota_spent, ("org_endpoint_quota_exceeded",)),
    # The MCP tool words an admission refusal on treg's key as the funds it needs.
    Control.CALL_ADMISSION: Spec(_admission_denies, ("admission_denied", "funds_required")),
    Control.END_USER: Spec(_end_user_spent, ("end_user_call_cap_reached",), prime=_end_user_prime),
    Control.TAGS: Spec(_tag_blocked, ("tag_blocked",), prime=_tags_prime),
    Control.OVERFLOW_OPT_OUT: Spec(_no_overflow, prime=_overflow_prime, happened=_overflowed),
    Control.OWN_KEY_FALLBACK_OPT_OUT: Spec(_no_fallback, prime=_fall_back, happened=_fell_back),
    Control.ARCHIVE_OPT_OUT: Spec(_no_archive, prime=_archive_prime, happened=_archived),
}

# How an unreachable pair shows itself where the call is answered at all: the phase that shows it, and
# what the call (or one of the entry's own calls) is refused with instead.
UNREACHABLE_SHOWN = {
    (Control.END_USER, Entry.SPONSORED): ("baseline", "sponsored_unsupported"),
    (Control.TAGS, Entry.SPONSORED): ("baseline", "sponsored_unsupported"),
    (Control.END_USER, Entry.HUB_STEP): ("baseline", "end_user_unsupported"),
}


def _says(code: str | None, codes: tuple[str, ...]) -> bool:
    return code is not None and any(code.startswith(c) for c in codes)


@dataclass
class Seen:
    outcome: Outcome
    refused: bool          # the call (or the call it runs under) was refused by the control
    child_refused: bool    # one of the entry's own calls was refused by it
    happened: bool | None  # an opt-out's behavior happened on the entry's calls
    kinds: tuple = ()      # what the entry's own calls were refused with


async def _attempt(env: Env, control: Control, entry: Entry, phase: str) -> Seen:
    spec = SPECS[control]
    await PREPARE.get(entry, _nothing)(env)
    if entry is Entry.PROVIDER_RESOURCES:
        env.headers["x-test-entry"] = entry.value
    await spec.prime(env)
    env.calls.clear()
    if phase == "before":
        await spec.refuse(env)
    elif phase == "at_child":
        env.at_child, env.refuse = SEEN_AS.get(entry, entry), spec.refuse
    outcome = await RUN[entry](env)
    if phase == "at_child":
        assert env.fired, f"no {entry.value} call started"
    own = _own_calls(env, entry)
    if entry in ROOTS:
        child_refused = False
    else:
        child_refused = any(_says(c.kind, spec.codes) for c in own)
    return Seen(outcome, _says(outcome.code, spec.codes), child_refused,
                spec.happened(env, entry) if spec.happened else None, tuple(c.kind for c in own if c.kind))


def _phases(control: Control, entry: Entry) -> tuple[str, ...]:
    found = controls.rule(control, entry)
    if found is None:
        return ("undecided",)
    if found.cell is Cell.UNREACHABLE:
        return ("unreachable",)
    return ("baseline", "before") if entry in ROOTS else ("baseline", "before", "at_child")


@pytest.mark.parametrize(("control", "entry", "phase"), [
    (c, e, p) for c, e in itertools.product(Control, Entry) for p in _phases(c, e)],
    ids=lambda v: v.value if isinstance(v, Enum) else v)
async def test_the_code_does_what_the_table_says(env, control, entry, phase):
    found = controls.rule(control, entry)
    assert found is not None, f"{control.value} x {entry.value} is not decided in controls.TABLE"
    assert found.why.strip(), "every cell says why"
    cell = found.cell
    assert not (entry in ROOTS and cell is Cell.PARENT), "a root call runs under no other call"
    spec = SPECS[control]

    if phase == "unreachable":
        if spec.happened is not None:
            seen = await _attempt(env, control, entry, "baseline")
            assert not seen.happened, f"{entry.value} does meet {control.value}: {seen}"
            return
        shown_in, instead = UNREACHABLE_SHOWN.get((control, entry), ("before", None))
        try:
            seen = await _attempt(env, control, entry, shown_in)
        except Unreachable:
            return
        assert not seen.refused and not seen.child_refused, seen
        assert instead is None or instead in (seen.outcome.code, *seen.kinds), seen
        return

    seen = await _attempt(env, control, entry, phase)
    if spec.happened is not None:
        expected = {
            "baseline": True,
            "before": cell is Cell.SKIP,
            "at_child": cell is not Cell.ENFORCE,
        }[phase]
        assert seen.happened is expected, seen
        return
    if phase == "baseline":
        assert seen.outcome.status < 400 and not seen.kinds, seen
    elif phase == "before":
        if cell is Cell.ENFORCE:
            assert seen.refused or seen.child_refused, seen
        elif cell is Cell.SKIP:
            assert not seen.refused and not seen.child_refused, seen
        else:
            assert seen.refused and not seen.child_refused, seen
    else:
        assert seen.child_refused is (cell is Cell.ENFORCE), seen


def test_every_column_execute_call_cannot_tell_apart_agrees_with_http():
    """`entry_of` reads the MCP tools, an arena leg and a provider read as `HTTP`, so for each
    control `execute_call` runs their cells must be what `HTTP`'s does (or the pair unreachable)."""
    inside = {Control.TOOL_ACCESS, Control.DENY_RULES, Control.MEMBER_DAILY_CAP,
              Control.CAPABILITY_PIN, Control.ORG_ENDPOINT_QUOTA, Control.CALL_ADMISSION, Control.END_USER,
              Control.TAGS, Control.OVERFLOW_OPT_OUT, Control.OWN_KEY_FALLBACK_OPT_OUT, Control.ARCHIVE_OPT_OUT}
    for control in inside:
        for entry in SEEN_AS:
            found = controls.rule(control, entry)
            assert found is not None and (found.cell is Cell.UNREACHABLE
                                          or controls.enforces(control, entry)
                                          == controls.enforces(control, Entry.HTTP)), (control, entry)

