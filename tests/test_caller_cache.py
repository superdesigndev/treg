"""Who a token is, kept a minute: an MCP `call` after the first reads nothing to learn its caller.

Every change to who may call reaches the next call at once when this process made it, and within
`callers.KEEP_S` when another process did (simulated here by writes that bypass the ORM session).
"""

from __future__ import annotations

import asyncio
import re
import time

import pytest
from fastapi import HTTPException
from sqlalchemy import delete, event, update

from conftest import unproven_member
from test_auth import _legacy_token
from test_archive import EP, platform_on as platform_on
from test_mcp import _call_tool, mcp_session
from test_mcp_oauth import _grant

from treg.application import callers
from treg.config import get_settings
from treg.domain.identity import mcp_oauth, session
from treg.infra import db
from treg.models import ApiKey, Membership, Org, Tool, User

SCOPES = "treg:catalog treg:call treg:read"
ADMIN = "caller-cache-admin"
_IDENTITY = re.compile(r'\bFROM\s+"?(user|org|membership|apikey|enterprisesso)"?(\s|$)', re.I)
# The call record writer's check that the team still stands (infra/team_guard.py), on PostgreSQL.
_TEAM_STANDS = re.compile(r'^SELECT org\.id\s+FROM org\s+WHERE org\.id IN ')


def _who_is_calling(statement: str) -> bool:
    """A read of the caller's own rows, or the team list's tool count."""
    if _TEAM_STANDS.match(statement):
        return False
    return bool(_IDENTITY.search(statement)) or "count(tool.id)" in statement


@pytest.fixture
def statements():
    seen: list[str] = []

    def record(_conn, _cursor, statement, *_args):
        seen.append(" ".join(statement.split()))

    engines = {engine.sync_engine for engine in db._engines}
    for engine in engines:
        event.listen(engine, "before_cursor_execute", record)
    yield seen
    for engine in engines:
        event.remove(engine, "before_cursor_execute", record)


@pytest.fixture
def clock(monkeypatch):
    now = [1_000.0]
    monkeypatch.setattr(callers, "_clock", lambda: now[0])
    return now


@pytest.fixture
def admin(monkeypatch):
    monkeypatch.setattr(get_settings(), "admin_token", ADMIN)
    return {"X-Treg-Token": ADMIN}


async def _echo(clients, org_id: int | None = None) -> str:
    """The team's own `echo` tool: a call to it moves no money."""
    if org_id is None:
        r = await clients.post("/tools", json={"name": "echo", "base_url": "http://upstream"})
        assert r.status_code == 200, r.text
    else:
        async with db.session_maker() as s:
            s.add(Tool(org_id=org_id, name="echo", base_url="http://upstream", host="upstream"))
            await s.commit()
    return "echo/anything"


def _oauth(user_id: int, org_id: int, token_version: int = 0) -> str:
    return mcp_oauth.make_access_token(user_id=user_id, org_id=org_id, scope=SCOPES,
                                       audience=mcp_oauth.mcp_resource_url(),
                                       token_version=token_version)


def _uid(token: str) -> int:
    return session.read_identity_claims(token)["uid"]


def _owner(clients) -> dict:
    """The owner's credential, kept for routes called while `mcp_session` has taken it off."""
    return {"X-Treg-Token": clients.headers["X-Treg-Token"]}


async def _org_id(clients) -> int:
    return (await clients.get("/auth/me")).json()["org_id"]


async def _additional_key(clients) -> tuple[str, int]:
    r = await clients.post(f"/orgs/{await _org_id(clients)}/api-keys", json={"name": "agent"})
    assert r.status_code == 200, r.text
    return r.json()["secret"], r.json()["id"]


async def _call(c, token: str, endpoint_id: str) -> dict:
    return await _call_tool(c, "call", {"endpoint_id": endpoint_id, "params": {"aweme_id": "7"}},
                            token=token)


def _served(out: dict) -> bool:
    return out.get("status") == 200


@pytest.mark.parametrize("credential", ["oauth", "default_key", "additional_key"])
@pytest.mark.parametrize("paid", [True, False], ids=["paid", "free"])
async def test_later_calls_read_nothing_about_the_caller(clients, platform_on, statements,
                                                         credential, paid):
    org_id = None
    if credential == "oauth":
        token, org_id = await _grant(clients, "connector@superdesign.dev", scope=SCOPES)
    elif credential == "default_key":
        token = clients.headers["X-Treg-Token"]
    else:
        token, _ = await _additional_key(clients)
    endpoint_id = EP if paid else await _echo(clients, org_id)

    async with mcp_session(clients) as c:
        assert _served(await _call(c, token, endpoint_id)), "the team's first call, stamped once"
        callers.clear()
        counts = []
        for _ in range(4):
            statements.clear()
            out = await _call(c, token, endpoint_id)
            assert _served(out), out
            counts.append([s for s in statements if _who_is_calling(s)])
    assert counts[0], "the first call reads who the caller is"
    assert counts[1:] == [[], [], []]


async def test_one_read_serves_concurrent_first_calls(clients, statements):
    token = _oauth(_uid(clients.headers["X-Treg-Token"]), await _org_id(clients))
    endpoint_id = await _echo(clients)
    async with mcp_session(clients) as c:
        await _call(c, token, endpoint_id)
        callers.clear()
        statements.clear()
        outs = await asyncio.gather(*(_call(c, token, endpoint_id) for _ in range(5)))
    assert all(_served(out) for out in outs), outs
    users = [s for s in statements if re.search(r'\bFROM\s+"?user"?(\s|$)', s, re.I)]
    assert len(users) == 2, users  # one grant exchange, one member resolution


async def test_a_read_outlives_an_asker_that_gave_up_and_drains(clients, statements):
    token, team = clients.headers["X-Treg-Token"], (await clients.get("/orgs")).json()[0]["slug"]
    asker = asyncio.create_task(callers.member(token, team))
    while not callers._known._running:
        await asyncio.sleep(0)
    asker.cancel()
    await callers.drain()
    assert asker.cancelled() and not callers._known._running
    statements.clear()
    assert (await callers.member(token, team)).org.slug == team
    assert statements == [], "the read the first asker started was kept for the next"


async def test_an_answer_is_kept_from_the_start_of_its_read(clients, clock, monkeypatch):
    token = clients.headers["X-Treg-Token"]
    reads = []
    real = callers.access.require_member

    async def slow(*args):
        reads.append(1)
        caller = await real(*args)
        clock[0] += 5
        return caller

    monkeypatch.setattr(callers.access, "require_member", slow)
    await callers.member(token, "")
    clock[0] += callers.KEEP_S - 6
    await callers.member(token, "")
    assert len(reads) == 1
    clock[0] += 1
    await callers.member(token, "")
    assert len(reads) == 2


async def test_a_read_still_going_after_a_minute_serves_no_new_asker(clients, clock, monkeypatch):
    token = clients.headers["X-Treg-Token"]
    real, stuck, reads = callers.access.require_member, asyncio.Event(), []

    async def read(*args):
        reads.append(1)
        if len(reads) == 1:
            await stuck.wait()
        return await real(*args)

    monkeypatch.setattr(callers.access, "require_member", read)
    first = asyncio.create_task(callers.member(token, ""))
    while not reads:
        await asyncio.sleep(0)
    clock[0] += callers.KEEP_S
    newer = await callers.member(token, "")
    assert len(reads) == 2
    stuck.set()
    await first
    assert await callers.member(token, "") is newer, "the old read replaces nothing"


async def test_another_teams_change_keeps_this_callers_answer(clients, statements):
    token = clients.headers["X-Treg-Token"]
    await callers.member(token, "")
    async with db.session_maker() as s:
        await s.execute(update(Org).where(Org.id == 10**6).values(first_call_at=None))
        await s.commit()
    statements.clear()
    await callers.member(token, "")
    assert statements == []


async def test_a_token_that_expires_is_refused_at_once(clients, monkeypatch):
    uid, slug = _uid(clients.headers["X-Treg-Token"]), (await clients.get("/orgs")).json()[0]["slug"]
    now = time.time()
    tokens = [_legacy_token(uid=uid, tv=0, exp=int(now) + 30), session.make_identity(uid, ttl=30)]
    for token in tokens:
        assert (await callers.member(token, slug)).user.id == uid
    monkeypatch.setattr(session.time, "time", lambda: now + 32)
    for token in tokens:
        with pytest.raises(HTTPException) as refused:
            await callers.member(token, slug)
        assert refused.value.status_code == 401


# ---- a change made by this process reaches the very next call ----------------------------------

async def test_revoking_tokens_stops_the_next_call(clients):
    endpoint_id = await _echo(clients)
    owner = _owner(clients)
    token = _oauth(_uid(clients.headers["X-Treg-Token"]), await _org_id(clients))
    async with mcp_session(clients) as c:
        assert _served(await _call(c, token, endpoint_id))
        r = await clients.post("/auth/revoke-tokens", headers=owner)
        assert r.status_code == 200, r.text
        assert not _served(await _call(c, token, endpoint_id))


@pytest.mark.parametrize("target", ["users", "orgs"])
async def test_suspending_stops_the_next_call(clients, admin, target):
    endpoint_id = await _echo(clients)
    uid, org_id = _uid(clients.headers["X-Treg-Token"]), await _org_id(clients)
    token = _oauth(uid, org_id)
    async with mcp_session(clients) as c:
        assert _served(await _call(c, token, endpoint_id))
        row = uid if target == "users" else org_id
        r = await clients.post(f"/admin/{target}/{row}/suspend", headers=admin, json={"value": True})
        assert r.status_code == 200, r.text
        assert not _served(await _call(c, token, endpoint_id))


async def test_removing_a_member_stops_the_next_call(clients):
    endpoint_id = await _echo(clients)
    member = await unproven_member(clients, "leaver@superdesign.dev")
    owner = _owner(clients)
    async with mcp_session(clients) as c:
        assert _served(await _call(c, member["token"], endpoint_id))
        r = await clients.delete(f"/orgs/{member['org_id']}/members/{_uid(member['token'])}",
                                 headers=owner)
        assert r.status_code == 200, r.text
        assert not _served(await _call(c, member["token"], endpoint_id))


async def test_revoking_a_key_stops_the_next_call(clients):
    endpoint_id = await _echo(clients)
    secret, key_id = await _additional_key(clients)
    revoke = f"/orgs/{await _org_id(clients)}/api-keys/{key_id}/revoke"
    owner = _owner(clients)
    async with mcp_session(clients) as c:
        assert _served(await _call(c, secret, endpoint_id))
        r = await clients.post(revoke, headers=owner)
        assert r.status_code == 200, r.text
        assert not _served(await _call(c, secret, endpoint_id))


@pytest.mark.parametrize("kind", ["default_human", "additional_human"])
async def test_rotating_a_key_stops_the_old_one_at_the_next_call(clients, kind):
    endpoint_id = await _echo(clients)
    org_id = await _org_id(clients)
    if kind == "additional_human":
        old, _ = await _additional_key(clients)
    else:
        old = clients.headers["X-Treg-Token"]
    key_id = next(k["id"] for k in (await clients.get(f"/orgs/{org_id}/api-keys")).json()
                  if k["kind"] == kind)
    owner = _owner(clients)
    async with mcp_session(clients) as c:
        assert _served(await _call(c, old, endpoint_id))
        r = await clients.post(f"/orgs/{org_id}/api-keys/{key_id}/rotate", headers=owner)
        assert r.status_code == 200, r.text
        assert not _served(await _call(c, old, endpoint_id))
        assert _served(await _call(c, r.json()["secret"], endpoint_id))


async def test_disabling_a_key_stops_the_next_call_and_enabling_it_serves_again(clients):
    endpoint_id = await _echo(clients)
    secret, key_id = await _additional_key(clients)
    keys = f"/orgs/{await _org_id(clients)}/api-keys/{key_id}"
    owner = _owner(clients)
    async with mcp_session(clients) as c:
        assert _served(await _call(c, secret, endpoint_id))
        r = await clients.post(f"{keys}/disable", headers=owner)
        assert r.status_code == 200, r.text
        assert not _served(await _call(c, secret, endpoint_id))
        r = await clients.post(f"{keys}/enable", headers=owner)
        assert r.status_code == 200, r.text
        assert _served(await _call(c, secret, endpoint_id))


async def test_a_changed_permission_reaches_the_next_call(clients):
    endpoint_id = await _echo(clients)
    member = await unproven_member(clients, "narrowed@superdesign.dev")
    path = f"/orgs/{member['org_id']}/members/{_uid(member['token'])}"
    owner = _owner(clients)
    async with mcp_session(clients) as c:
        assert _served(await _call(c, member["token"], endpoint_id))
        r = await clients.patch(f"{path}/access", json={"tool_access": [], "local_run_enabled": False},
                                headers=owner)
        assert r.status_code == 200, r.text
        assert not _served(await _call(c, member["token"], endpoint_id))


async def test_a_changed_role_reaches_the_next_call(clients):
    """An owner is never held to the tool list; demoted, the member's empty list applies at once."""
    endpoint_id = await _echo(clients)
    member = await unproven_member(clients, "demoted@superdesign.dev")
    path = f"/orgs/{member['org_id']}/members/{_uid(member['token'])}"
    r = await clients.patch(f"{path}/access", json={"tool_access": [], "local_run_enabled": False})
    assert r.status_code == 200, r.text
    assert (await clients.patch(path, json={"role": "owner"})).status_code == 200
    owner = _owner(clients)
    async with mcp_session(clients) as c:
        assert _served(await _call(c, member["token"], endpoint_id))
        assert (await clients.patch(path, json={"role": "member"}, headers=owner)).status_code == 200
        assert not _served(await _call(c, member["token"], endpoint_id))


async def test_resending_the_team_spend_limit_reaches_the_next_call(clients, platform_on):
    """Setting the team default puts every member back on it, even when the figure is unchanged."""
    member = await unproven_member(clients, "capped@superdesign.dev")
    org_id = member["org_id"]
    assert (await clients.patch(f"/orgs/{org_id}/settings",
                                json={"member_daily_spend_cap_micro": 0})).status_code == 200
    r = await clients.patch(f"/orgs/{org_id}/members/{_uid(member['token'])}/spend-cap",
                            json={"daily_spend_cap_micro": -1})
    assert r.status_code == 200, r.text
    owner = _owner(clients)
    async with mcp_session(clients) as c:
        assert _served(await _call(c, member["token"], EP)), "the team's first call, stamped once"
        assert _served(await _call(c, member["token"], EP))
        r = await clients.patch(f"/orgs/{org_id}/settings", json={"member_daily_spend_cap_micro": 0},
                                headers=owner)
        assert r.status_code == 200, r.text
        assert not _served(await _call(c, member["token"], EP))


# ---- the HTTP call road -------------------------------------------------------------------------

async def test_a_second_call_reads_nothing_to_learn_its_caller(clients, statements):
    endpoint_id = await _echo(clients)
    secret, _ = await _additional_key(clients)
    headers = {"X-Treg-Token": secret}
    for _ in range(2):   # the first call stamps the team's row, which drops the answer once
        assert (await clients.get(f"/call/{endpoint_id}", headers=headers)).status_code == 200
    statements.clear()
    assert (await clients.get(f"/call/{endpoint_id}", headers=headers)).status_code == 200
    assert [s for s in statements if _who_is_calling(s)] == []


async def test_a_refusal_is_read_again_each_time(clients, statements):
    for _ in range(2):
        statements.clear()
        r = await clients.get("/call/echo/x", headers={"X-Treg-Token": "treg_unknown"})
        assert r.status_code == 401
        assert any(_who_is_calling(s) for s in statements)


# ---- a change another process made reaches calls here within the cache lifetime ----------------

async def _elsewhere(statement) -> None:
    """A write that bypasses this process's ORM sessions, as another process's would."""
    async with db._engine.begin() as conn:
        await conn.execute(statement)


async def _held_then_refused(c, clock, token: str, endpoint_id: str, change) -> None:
    for _ in range(2):  # the team's first call stamps its team row, which drops the answer once
        assert _served(await _call(c, token, endpoint_id))
    await change()
    clock[0] += callers.KEEP_S - 1
    assert _served(await _call(c, token, endpoint_id)), "within the cache lifetime"
    clock[0] += 2
    assert not _served(await _call(c, token, endpoint_id)), "past the cache lifetime"


@pytest.mark.parametrize("change", ["token_version", "user_suspended", "org_suspended"])
async def test_another_process_revoking_a_grant_applies_within_the_cache_lifetime(
        clients, clock, change):
    endpoint_id = await _echo(clients)
    uid, org_id = _uid(clients.headers["X-Treg-Token"]), await _org_id(clients)
    token = _oauth(uid, org_id)
    statement = {
        "token_version": update(User).where(User.id == uid).values(token_version=User.token_version + 1),
        "user_suspended": update(User).where(User.id == uid).values(suspended=True),
        "org_suspended": update(Org).where(Org.id == org_id).values(suspended=True),
    }[change]
    async with mcp_session(clients) as c:
        await _held_then_refused(c, clock, token, endpoint_id, lambda: _elsewhere(statement))


async def test_another_process_revoking_a_key_applies_within_the_cache_lifetime(clients, clock):
    endpoint_id = await _echo(clients)
    secret, key_id = await _additional_key(clients)
    statement = update(ApiKey).where(ApiKey.id == key_id).values(state="revoked")
    async with mcp_session(clients) as c:
        await _held_then_refused(c, clock, secret, endpoint_id, lambda: _elsewhere(statement))


@pytest.mark.parametrize("change", ["removed", "no_tools", "demoted"])
async def test_another_process_changing_a_membership_applies_within_the_cache_lifetime(
        clients, clock, change):
    endpoint_id = await _echo(clients)
    member = await unproven_member(clients, "elsewhere@superdesign.dev")
    uid = _uid(member["token"])
    path = f"/orgs/{member['org_id']}/members/{uid}"
    if change == "demoted":
        r = await clients.patch(f"{path}/access", json={"tool_access": [], "local_run_enabled": False})
        assert r.status_code == 200, r.text
        assert (await clients.patch(path, json={"role": "owner"})).status_code == 200
    mine = (Membership.user_id == uid) & (Membership.org_id == member["org_id"])

    async def apply() -> None:
        if change == "removed":
            await _elsewhere(update(ApiKey).where(ApiKey.identity_label == "elsewhere@superdesign.dev")
                             .values(membership_id=None, state="revoked"))
            await _elsewhere(delete(Membership).where(mine))
        elif change == "no_tools":
            await _elsewhere(update(Membership).where(mine).values(tool_access=[]))
        else:
            await _elsewhere(update(Membership).where(mine).values(role="member"))

    async with mcp_session(clients) as c:
        await _held_then_refused(c, clock, member["token"], endpoint_id, apply)
