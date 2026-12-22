"""A team-pinned MCP grant that still names a renamed team's retired slug acts for that team."""
from __future__ import annotations

import json

from conftest import verified_signup
from httpx import AsyncClient

from treg.domain.identity import session
from test_mcp import _call_tool, mcp_session


async def _team(clients: AsyncClient, email: str) -> tuple[int, str, int]:
    tok = (await verified_signup(clients, json={"email": email})).json()["token"]
    team = (await clients.post("/orgs", headers={"X-Treg-Token": tok}, json={"name": "Team A"})).json()
    keys = (await clients.get(f"/orgs/{team['org_id']}/api-keys",
                              headers={"X-Treg-Token": team["token"]})).json()
    uid = next(row["user_id"] for row in keys if row.get("user_id"))
    return team["org_id"], team["token"], uid


async def _rename(clients: AsyncClient, org_id: int, token: str, slug: str) -> None:
    r = await clients.patch(f"/orgs/{org_id}", headers={"X-Treg-Token": token}, json={"slug": slug})
    assert r.status_code == 200, r.text


async def _mcp(clients: AsyncClient, tool: str, args: dict, token: str) -> dict:
    async with mcp_session(clients) as c:
        return await _call_tool(c, tool, args, token=token)


async def test_pinned_default_key_naming_the_retired_slug_acts_for_the_renamed_team(clients):
    org_id, otok, _ = await _team(clients, "renamed-owner@example.com")
    made = await clients.post("/tools", headers={"X-Treg-Token": otok},
                              json={"name": "echo", "base_url": "http://upstream"})
    assert made.status_code == 200, made.text
    await _rename(clients, org_id, otok, "team-b")

    for tool, args in (("balance", {}), ("my_tools", {})):
        out = await _mcp(clients, tool, args, otok)
        assert out.get("team") == "team-b", (tool, out)
        assert out.get("team_name") == "Team A", (tool, out)
        assert "hint" not in out, (tool, out)
    out = await _mcp(clients, "call", {"endpoint_id": "echo/ping", "method": "GET"}, otok)
    assert out.get("status") == 200, out
    out = await _mcp(clients, "call_result", {"call_id": out["call_id"]}, otok)
    assert "no longer available" not in json.dumps(out), out


async def test_pinned_identity_key_naming_the_retired_slug_acts_for_the_renamed_team(clients):
    org_id, otok, uid = await _team(clients, "renamed-scoped@example.com")
    scoped = session.make_identity(uid, org="team-a")
    await _rename(clients, org_id, otok, "team-b")
    out = await _mcp(clients, "balance", {}, scoped)
    assert out.get("team") == "team-b", out


async def test_a_pin_naming_no_current_or_retired_slug_is_still_unavailable(clients):
    org_id, otok, uid = await _team(clients, "renamed-twice@example.com")
    await _rename(clients, org_id, otok, "team-b")
    # Only the latest retired slug is an alias; a second rename drops the first one, as over HTTP.
    await _rename(clients, org_id, otok, "team-c")
    out = await _mcp(clients, "balance", {}, otok)
    assert out == {"error": "the team named in this grant (team-a) is no longer available"}, out

    unknown = session.make_identity(uid, org="no-such-team")
    out = await _mcp(clients, "balance", {}, unknown)
    assert out == {"error": "the team named in this grant (no-such-team) is no longer available"}, out

    # Another user's renamed team: its retired slug must not move this grant onto that team.
    other_org, other_tok, _ = await _team(clients, "foreign-owner@example.com")
    orgs = (await clients.get("/orgs", headers={"X-Treg-Token": other_tok})).json()
    other_slug = next(o["slug"] for o in orgs if o["org_id"] == other_org)
    await _rename(clients, other_org, other_tok, "team-q")
    foreign = session.make_identity(uid, org=other_slug)
    out = await _mcp(clients, "balance", {}, foreign)
    assert out == {"error": f"the team named in this grant ({other_slug}) is no longer available"}, out
