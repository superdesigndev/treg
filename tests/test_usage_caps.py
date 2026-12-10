"""Per-user daily usage caps (usage-metering v1). Membership.daily_call_cap (-1 = unlimited) bounds
how many usage events a member may produce per UTC day in an org; the count spans ALL kinds — proxy
calls + local-run grants (CallRecord) + server runs (RunRecord) — enforced before each executes.
Soft by design (best-effort audit → fails open), so these tests seed records deterministically.
"""

from __future__ import annotations

from datetime import date, timedelta
from unittest.mock import Mock

from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncConnection
from sqlmodel import select

from treg import audit
from treg.application.call import authorize
from treg.domain.governance import usage as usage_policy
from treg.domain.governance.usage import count_today
from treg.timeutil import utcnow_naive as _utcnow_naive
from treg.infra.db import session_maker
from treg.models import CallRecord, Membership, RunRecord, User
from conftest import accept_with_code


async def _set_cap(cap: int, email: str = "tim@superdesign.dev") -> int:
    """Set a member's daily cap directly (the admin endpoint is step 3); returns their org_id."""
    async with session_maker() as s:
        uid = (await s.execute(select(User.id).where(User.email == email))).scalar_one()
        m = (await s.execute(select(Membership).where(Membership.user_id == uid))).scalars().first()
        m.daily_call_cap = cap
        org_id = m.org_id
        await s.commit()
    return org_id


async def _seed_call(org_id: int, email: str, *, days_ago: int = 0) -> None:
    async with session_maker() as s:
        s.add(CallRecord(org_id=org_id, user_email=email, tool_name="t", method="GET", path="/x",
                         status_code=200, created_at=_utcnow_naive() - timedelta(days=days_ago)))
        await s.commit()


async def _seed_run(org_id: int, email: str) -> None:
    async with session_maker() as s:
        s.add(RunRecord(org_id=org_id, user_email=email, bundle_name="t", argv=[], exit_code=0,
                        duration_ms=1, created_at=_utcnow_naive()))
        await s.commit()


async def _mk_echo_tool(c: AsyncClient, name: str = "echo") -> None:
    r = await c.post("/tools", json={"name": name, "base_url": "http://upstream", "bindings": []})
    assert r.status_code == 200, r.text


async def _counter(org_id: int, email: str) -> tuple[int, date | None]:
    async with session_maker() as s:
        uid = (await s.execute(select(User.id).where(User.email == email))).scalar_one()
        m = (await s.execute(select(Membership).where(
            Membership.user_id == uid, Membership.org_id == org_id))).scalar_one()
        return m.calls_today, m.calls_today_day


async def _set_counter(org_id: int, email: str, n: int, day: date) -> None:
    async with session_maker() as s:
        uid = (await s.execute(select(User.id).where(User.email == email))).scalar_one()
        m = (await s.execute(select(Membership).where(
            Membership.user_id == uid, Membership.org_id == org_id))).scalar_one()
        m.calls_today, m.calls_today_day = n, day
        await s.commit()


async def test_runs_and_calls_share_one_gate(clients: AsyncClient):
    """Prior events already on today's counter (from runs or calls alike) block the next call, and
    a refused call does not move the counter."""
    await _mk_echo_tool(clients)
    org_id = await _set_cap(2)
    today = _utcnow_naive().date()
    await _set_counter(org_id, "tim@superdesign.dev", 2, today)  # two prior events today
    blocked = await clients.get("/call/echo/anything")
    assert blocked.status_code == 429 and "2/2" in blocked.json()["detail"]
    assert await _counter(org_id, "tim@superdesign.dev") == (2, today)  # refused = not counted


async def test_cap_is_per_member_not_global(clients: AsyncClient):
    """Capping one member must not affect another in the same org."""
    await _mk_echo_tool(clients)
    org_id = await _set_cap(1)
    assert (await clients.get("/call/echo/anything")).status_code == 200  # tim is now at his cap
    # invite bob into the SAME org (default cap -1)
    code = (await clients.post(f"/orgs/{org_id}/invites", json={"email": "bob@x.io", "role": "member"})).json()["code"]
    btok = (await accept_with_code(clients, json={"code": code, "email": "bob@x.io"})).json()["token"]

    assert (await clients.get("/call/echo/anything")).status_code == 429  # tim blocked
    bob = await clients.get("/call/echo/anything", headers={"X-Treg-Token": btok})
    assert bob.status_code == 200  # bob unaffected


async def test_yesterdays_usage_does_not_count_today(clients: AsyncClient):
    await _mk_echo_tool(clients)
    org_id = await _set_cap(1)
    today = _utcnow_naive().date()
    await _set_counter(org_id, "tim@superdesign.dev", 1, today - timedelta(days=1))  # yesterday's
    assert (await clients.get("/call/echo/anything")).status_code == 200  # a new day starts from 0
    assert await _counter(org_id, "tim@superdesign.dev") == (1, today)  # ...and this was its first
    blocked = await clients.get("/call/echo/anything")
    assert blocked.status_code == 429 and "daily usage limit" in blocked.json()["detail"]


async def test_setting_a_cap_seeds_the_counter_from_todays_journal(clients: AsyncClient):
    """Unlimited members are not counted on the call path, so a cap set mid-day starts from what the
    journal says they already used - not from zero."""
    await _mk_echo_tool(clients)
    org_id = await _get_org_id()
    for _ in range(3):
        assert (await clients.get("/call/echo/anything")).status_code == 200
    await audit.drain()
    await _seed_run(org_id, "tim@superdesign.dev")  # a server run counts too: 4 events in the journal
    uid = [x["user_id"] for x in (await clients.get(f"/orgs/{org_id}/members")).json()
           if x["email"] == "tim@superdesign.dev"][0]
    assert (await clients.patch(f"/orgs/{org_id}/members/{uid}/cap", json={"daily_call_cap": 5})).status_code == 200
    assert await _counter(org_id, "tim@superdesign.dev") == (4, _utcnow_naive().date())
    assert (await clients.get("/call/echo/anything")).status_code == 200  # 5th
    assert (await clients.get("/call/echo/anything")).status_code == 429  # 6th


async def test_counter_agrees_with_the_journal_after_real_calls(clients: AsyncClient):
    await _mk_echo_tool(clients)
    org_id = await _set_cap(10)
    for _ in range(4):
        assert (await clients.get("/call/echo/anything")).status_code == 200
    await audit.drain()
    async with session_maker() as s:
        journal = await count_today(s, org_id, "tim@superdesign.dev")
    today = _utcnow_naive().date()
    assert await _counter(org_id, "tim@superdesign.dev") == (journal, today) == (4, today)


async def test_call_gate_takes_the_slot_on_an_autocommit_connection(clients: AsyncClient, monkeypatch):
    """The member's row is a lock each of their calls waits on; taken inside a multi-statement
    transaction it stays locked until this process sends COMMIT, and a busy member's calls queue."""
    await _mk_echo_tool(clients)
    await _set_cap(5)
    seen: list[str | None] = []
    take = usage_policy.take_daily_slot

    async def spy(db, *args, **kwargs):
        seen.append(db.sync_connection.get_execution_options().get("isolation_level")
                    if isinstance(db, AsyncConnection) else None)
        return await take(db, *args, **kwargs)

    monkeypatch.setattr(usage_policy, "take_daily_slot", spy)
    assert (await clients.get("/call/echo/anything")).status_code == 200
    assert seen == ["AUTOCOMMIT"]


async def test_unmetered_member_takes_no_slot_connection(clients: AsyncClient, monkeypatch):
    await _mk_echo_tool(clients)
    await _set_cap(-1)

    factory = Mock(side_effect=OSError("must not be opened"))
    monkeypatch.setattr(authorize, "autocommit_connection", factory)
    assert (await clients.get("/call/echo/anything")).status_code == 200
    factory.assert_not_called()


async def test_slot_connection_failure_fails_open(clients: AsyncClient, monkeypatch):
    await _mk_echo_tool(clients)
    await _set_cap(0)

    def unavailable():
        raise OSError("pool unavailable")

    monkeypatch.setattr(authorize, "autocommit_connection", unavailable)
    assert (await clients.get("/call/echo/anything")).status_code == 200


async def test_refusal_stands_when_the_count_for_its_message_cannot_be_read(clients: AsyncClient, monkeypatch):
    await _mk_echo_tool(clients)
    await _set_cap(0)

    def unreadable(*_args, **_kwargs):
        raise OSError("connection lost")

    monkeypatch.setattr(usage_policy, "select", unreadable)
    r = await clients.get("/call/echo/anything")
    assert r.status_code == 429
    assert "daily usage limit reached" in r.text


async def _get_org_id(email: str = "tim@superdesign.dev") -> int:
    async with session_maker() as s:
        uid = (await s.execute(select(User.id).where(User.email == email))).scalar_one()
        return (await s.execute(select(Membership.org_id).where(Membership.user_id == uid))).scalars().first()


async def _invite(clients: AsyncClient, org_id: int, email: str, role: str) -> str:
    code = (await clients.post(f"/orgs/{org_id}/invites", json={"email": email, "role": role})).json()["code"]
    return (await accept_with_code(clients, json={"code": code, "email": email})).json()["token"]


# ---- step 3: the endpoints -----------------------------------------------------------------
async def test_usage_endpoint_is_admin_only(clients: AsyncClient):
    org_id = await _get_org_id()
    vtok = await _invite(clients, org_id, "v@x.io", "viewer")
    assert (await clients.get(f"/orgs/{org_id}/usage", headers={"X-Treg-Token": vtok})).status_code == 403


async def test_set_cap_is_admin_only_and_validated(clients: AsyncClient):
    org_id = await _get_org_id()
    mtok = await _invite(clients, org_id, "m@x.io", "member")
    mid = [x["user_id"] for x in (await clients.get(f"/orgs/{org_id}/members")).json() if x["email"] == "m@x.io"][0]

    ok = await clients.patch(f"/orgs/{org_id}/members/{mid}/cap", json={"daily_call_cap": 5})
    assert ok.status_code == 200 and ok.json()["daily_call_cap"] == 5
    assert (await clients.patch(f"/orgs/{org_id}/members/{mid}/cap", json={"daily_call_cap": -1})).status_code == 200  # unlimited
    assert (await clients.patch(f"/orgs/{org_id}/members/{mid}/cap", json={"daily_call_cap": -5})).status_code == 422  # invalid
    # the member cannot set caps (not an admin)
    assert (await clients.patch(f"/orgs/{org_id}/members/{mid}/cap", json={"daily_call_cap": 1},
                                headers={"X-Treg-Token": mtok})).status_code == 403


async def test_list_members_shows_cap_and_used_today(clients: AsyncClient):
    org_id = await _set_cap(7)
    await _seed_call(org_id, "tim@superdesign.dev")
    tim = [x for x in (await clients.get(f"/orgs/{org_id}/members")).json() if x["email"] == "tim@superdesign.dev"][0]
    assert tim["daily_call_cap"] == 7 and tim["used_today"] == 1


async def test_usage_me(clients: AsyncClient):
    org_id = await _set_cap(9)
    await _seed_call(org_id, "tim@superdesign.dev")
    me = (await clients.get("/usage/me")).json()
    assert me["cap"] == 9 and me["used_today"] == 1 and me["org"]


async def test_count_today_sums_calls_and_runs(clients: AsyncClient):
    org_id = await _set_cap(-1)  # cap irrelevant here; just exercising the counter
    email = "tim@superdesign.dev"
    async with session_maker() as s:
        before = await count_today(s, org_id, email)
    await _seed_call(org_id, email)
    await _seed_run(org_id, email)
    await _seed_call(org_id, email, days_ago=2)  # old — must NOT count
    async with session_maker() as s:
        after = await count_today(s, org_id, email)
    assert after - before == 2
