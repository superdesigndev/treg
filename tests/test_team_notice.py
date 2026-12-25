"""A notice left for a team rides one fresh answer, once, to a client that shows it."""
import pytest

from test_hints import _platform_call
from test_mcp import _call_tool, mcp_session
from treg.config import get_settings
from treg.infra import kv

ADMIN = {"X-Treg-Token": "ENV-ADMIN-SECRET"}
CLI = {"X-Treg-Client": "claude-code", "X-Treg-Hints": "review,mark,feedback,notice"}
TEXT = "treg refunded $0.22 to your team's balance. There is nothing you need to do."
HEADER = "X-Treg-Hint-Text"
NOTICE = {"X-Treg-Hint": "notice", "X-Treg-Hint-Audience": "user", HEADER: TEXT}


@pytest.fixture
async def team(clients, monkeypatch):
    monkeypatch.setattr(get_settings(), "admin_token", ADMIN["X-Treg-Token"])
    return (await clients.get("/orgs")).json()[0]["org_id"]


async def _leave(clients, org_id, **fields):
    return await clients.put(f"/admin/orgs/{org_id}/user-notice", headers=ADMIN,
                             json={"id": "refund-1", "text": TEXT, **fields})


async def _call(clients, **headers):
    return await clients.get("/call/example.search", headers={**CLI, **headers})


async def test_one_answer_carries_it_and_the_same_notice_cannot_be_left_again(
        clients, team, monkeypatch, posthog_events):
    _platform_call(monkeypatch)
    assert (await _leave(clients, team)).status_code == 200
    first, second = await _call(clients), await _call(clients)
    assert NOTICE.items() <= {k: first.headers.get(k) for k in NOTICE}.items() and first.content == b"{}"
    assert HEADER not in second.headers
    [sent] = await posthog_events("user_notice_sent")
    assert (sent["properties"]["notice"], sent["properties"]["client"]) == ("refund-1", "claude-code")
    assert sent["properties"]["call_ref"] == first.headers["X-Treg-Call-Id"]
    assert (await _leave(clients, team)).status_code == 409
    assert (await _leave(clients, team, id="refund-2")).status_code == 200


async def test_a_notice_left_again_while_a_call_shows_it_is_not_shown_twice(clients, team, monkeypatch):
    _platform_call(monkeypatch)
    await _leave(clients, team)
    assert (await _call(clients)).headers[HEADER] == TEXT

    async def read_before_that_call(*args):
        return False

    monkeypatch.setattr(kv.store(), "has_flag", read_before_that_call)
    assert (await _leave(clients, team)).status_code == 200
    assert HEADER not in (await _call(clients)).headers


async def test_the_answer_with_a_notice_carries_no_invitation(clients, team, monkeypatch):
    _platform_call(monkeypatch)
    monkeypatch.setattr(get_settings(), "feedback_hint_rate", 1)
    await _leave(clients, team)
    first, second = await _call(clients), await _call(clients)
    assert first.headers["X-Treg-Hint"] == "notice"
    assert second.headers["X-Treg-Hint"] == "feedback"


@pytest.mark.parametrize("headers", [
    {"X-Treg-Hints": "review,mark,feedback"}, {"X-Treg-Hints": ""}, {"X-Treg-End-User": "cust-1"}])
async def test_a_client_that_would_not_show_it_to_the_team_leaves_it_waiting(clients, team, monkeypatch, headers):
    _platform_call(monkeypatch)
    await _leave(clients, team)
    assert HEADER not in (await _call(clients, **headers)).headers
    assert (await _call(clients)).headers[HEADER] == TEXT


@pytest.mark.parametrize("header", [
    (b"x-treg-result-state", b"empty"), (b"x-treg-upstream-failed", b"task failed"),
    (b"x-treg-idempotent-replay", b"true"), (b"x-treg-reserved-micro", b"5"),
    (b"x-treg-route-outcome", b"pending")])
async def test_an_answer_that_is_not_a_fresh_result_leaves_it_waiting(clients, team, monkeypatch, header):
    _platform_call(monkeypatch, upstream_headers=(header,))
    await _leave(clients, team)
    assert HEADER not in (await _call(clients)).headers
    _platform_call(monkeypatch)
    assert (await _call(clients)).headers[HEADER] == TEXT


async def test_another_team_never_reads_it(clients, team):
    await _own_tool(clients)
    other = {"X-Treg-Token": (await clients.post("/orgs", json={"name": "Other"})).json()["token"]}
    await _own_tool(clients, other)
    await _leave(clients, team)
    theirs = await clients.get("/call/echo/hello", headers={**CLI, **other})
    ours = await clients.get("/call/echo/hello", headers=CLI)
    assert theirs.status_code == ours.status_code == 200
    assert HEADER not in theirs.headers and ours.headers[HEADER] == TEXT


async def test_a_withdrawn_notice_is_not_sent(clients, team, monkeypatch):
    _platform_call(monkeypatch)
    await _leave(clients, team)
    gone = await clients.delete(f"/admin/orgs/{team}/user-notice", headers=ADMIN)
    assert gone.json() == {"org_id": team, "withdrawn": "refund-1"}
    assert HEADER not in (await _call(clients)).headers


@pytest.mark.parametrize("fields", [{"text": "two\nlines"}, {"text": "caf\u00e9"}, {"text": "x" * 401}, {"id": "Bad Id"}])
async def test_words_a_header_cannot_carry_are_refused(clients, team, fields):
    assert (await _leave(clients, team, **fields)).status_code == 422


async def test_only_an_admin_leaves_one_and_only_for_a_real_team(clients, team):
    r = await clients.put(f"/admin/orgs/{team}/user-notice", json={"id": "x", "text": TEXT})
    assert r.status_code in (401, 403)
    assert (await _leave(clients, 987654)).status_code == 404


async def test_a_store_that_is_down_never_costs_the_answer(clients, team, monkeypatch):
    async def down(*args, **kwargs):
        raise RuntimeError("store down")

    async def refuses(*args, **kwargs):
        return False

    _platform_call(monkeypatch)
    monkeypatch.setattr(kv.store(), "take_text", down)
    answer = await _call(clients)
    assert answer.status_code == 200 and answer.content == b"{}" and HEADER not in answer.headers
    monkeypatch.setattr(kv.store(), "set_text", refuses)
    assert (await _leave(clients, team)).status_code == 503


async def _own_tool(clients, headers=None):
    await clients.post("/tools", headers=headers, json={"name": "echo", "base_url": "http://upstream"})


async def test_the_team_mcp_returns_it_as_user_notice_once(clients, team):
    await _own_tool(clients)
    await _leave(clients, team)
    token = clients.headers["X-Treg-Token"]
    async with mcp_session(clients) as c:
        args = {"endpoint_id": "echo/hello", "params": {}}
        first = await _call_tool(c, "call", args, token=token)
        second = await _call_tool(c, "call", args, token=token)
    assert first["status"] == 200 and first["user_notice"] == TEXT
    assert second["status"] == 200 and not second.get("user_notice")


async def test_the_team_mcp_returns_it_when_the_hint_slot_is_taken(clients, team, monkeypatch):
    from treg.application.call import run

    await _own_tool(clients)
    await _leave(clients, team)
    execute = run.execute_call

    async def relayed(context, client):
        answer = await execute(context, client)
        answer.raw_headers = (*answer.raw_headers, (b"x-treg-served-via", b"overflow:relay"))
        return answer

    monkeypatch.setattr(run, "execute_call", relayed)
    token = clients.headers["X-Treg-Token"]
    async with mcp_session(clients) as c:
        out = await _call_tool(c, "call", {"endpoint_id": "echo/hello", "params": {}}, token=token)
    assert "overflow relay" in out["hint"] and out["user_notice"] == TEXT
