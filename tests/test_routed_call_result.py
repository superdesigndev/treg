"""Recover the raw answer of the served child through a routed call's own ID."""

from __future__ import annotations

import json
from datetime import timedelta

import pytest
from httpx import AsyncClient
from sqlmodel import select

from conftest import verified_signup
from treg import archive, audit
from treg.application.asynctasks import WITHHELD_ERROR
from treg.application.call import service as call_service, suppression
from treg.config import get_settings
from treg.infra.db import session_maker
from treg.models import ArchiveSnapshot, AsyncTaskRecord, CallRecord, CallTask, EndUser
from treg.timeutil import utcnow_naive

from test_archive_r2 import r2  # noqa: F401
from test_dropcontact_routing import _relay as dropcontact_relay, dropcontact_platform  # noqa: F401
from test_marketplace_call import _balance, platform_on  # noqa: F401
from test_mcp import _call_tool, mcp_session
from test_route_confirm import _hunter
from test_route_served_child import TOMBA_MISS
from test_route_verify import ASK, FIND, _relay, verifiers_on  # noqa: F401
from test_suppression_call import _block, suppression_on  # noqa: F401
from test_tag_billing import _mint_agent, _org_id
from test_routing import ROUTED, _relay_by_provider, enrichment_on  # noqa: F401


async def test_a_routed_call_result_names_its_child_calls(clients: AsyncClient, enrichment_on, monkeypatch):
    seen = []
    monkeypatch.setattr(call_service, "relay", _relay_by_provider(
        {"tomba": [(503, {"error": "down"})],
         "findymail": [(200, {"contact": {"name": "Ada Example", "email": "ada@example.com"}})]}, seen))
    r = await clients.post(f"/call/{ROUTED}", json={"full_name": "Ada Example", "domain": "example.com"},
                           headers={"X-Treg-Route-Prefer": "tomba,findymail"})
    assert r.status_code == 200, r.text
    await audit.drain()
    ref = r.headers["X-Treg-Call-Id"]
    got = await clients.get(f"/calls/{ref}/result")
    assert got.status_code == 200, got.text
    d = got.json()
    assert d["credential_tier"] == "routed" and d["stored"] is False
    assert "child" in d["note"] and "own tools" not in d["note"]
    kids = d["children"]
    assert [k["call_ref"] for k in kids] == [f"{ref}:r0", f"{ref}:r1"]
    assert [(k["endpoint_id"], k["status_code"]) for k in kids] == [
        (t["endpoint_id"], t["status"]) for t in r.json()["_treg"]["tried"]]
    # Each child is readable through the same endpoint.
    child = await clients.get(f"/calls/{kids[1]['call_ref']}/result")
    assert child.status_code == 200 and child.json()["endpoint_id"] == r.json()["_treg"]["served_by"]


async def test_a_routed_call_result_lists_only_children_written_during_its_run(
        clients: AsyncClient, enrichment_on, monkeypatch):
    """The children are read within the parent's run, so a row bearing the parent's prefix from
    long before it started is not one of them."""
    monkeypatch.setattr(call_service, "relay", _relay_by_provider(
        {"tomba": [(200, {"data": {"email": "ada@example.com"}})]}, []))
    r = await clients.post(f"/call/{ROUTED}", json={"full_name": "Ada Example", "domain": "example.com"})
    assert r.status_code == 200, r.text
    await audit.drain()
    ref = r.headers["X-Treg-Call-Id"]
    async with session_maker() as db:
        parent = (await db.execute(select(CallRecord).where(CallRecord.call_ref == ref))).scalar_one()
        db.add(CallRecord(org_id=parent.org_id, user_email=parent.user_email, tool_name="x",
                          method="GET", path="/", status_code=200, call_ref=f"{ref}:r9",
                          created_at=parent.created_at - timedelta(minutes=30)))
        await db.commit()
    kids = (await clients.get(f"/calls/{ref}/result")).json()["children"]
    assert [k["call_ref"] for k in kids] == [f"{ref}:r0"]


async def _waterfall(clients, monkeypatch, seen, **extra):
    monkeypatch.setattr(get_settings(), "archive_mode", "shadow")
    status, hit = _hunter("ada@example.com")
    monkeypatch.setattr(call_service, "relay", _relay(
        {"tomba": [TOMBA_MISS], "hunter": [(status, {**hit, **extra})]}, seen))
    r = await clients.post(f"/call/{FIND}", json=ASK, headers={"X-Treg-Meta": "customer=a"})
    assert r.status_code == 200, r.text
    assert [t["outcome"] for t in r.json()["_treg"]["tried"]] == ["miss", "hit"]
    await archive.drain()
    await audit.drain()
    return r.headers["X-Treg-Call-Id"], r.json()["raw"]


async def test_recover_served_answer_by_parent_over_http_and_mcp(clients, verifiers_on, r2, monkeypatch):
    monkeypatch.setattr(get_settings(), "platform_providers", "tomba,hunter")
    monkeypatch.setattr(get_settings(), "archive_body_read_result", "r2-first")
    seen = []
    ref, raw = await _waterfall(clients, monkeypatch, seen, extra="x" * 9000)
    balance = await _balance(clients)
    before = r2.get_calls
    receipt = (await clients.get(f"/calls/{ref}/result")).json()
    assert r2.get_calls > before
    assert receipt["stored"] and receipt["call_ref"] == ref and receipt["endpoint_id"] == FIND
    assert receipt["served_call_ref"] == f"{ref}:r1" and receipt["served_provider"] == "hunter"
    assert receipt["served_endpoint_id"] == "hunter.people.email.find" and "raw" in receipt["note"]
    assert [(c["call_ref"], c["status_code"]) for c in receipt["children"]] == [(f"{ref}:r0", 200), (f"{ref}:r1", 200)]
    text = receipt["response"]["body_text"]
    assert json.loads(text) == raw
    page = (await clients.get(f"/calls/{receipt['id']}/result", params={"offset": 4, "limit": 6})).json()
    assert page["request"] is None and page["response"]["body_text"] == text[4:10]
    token = clients.headers["X-Treg-Token"]
    async with mcp_session(clients) as client:
        whole = await _call_tool(client, "call_result", {"call_id": ref}, token)
        partial = await _call_tool(client, "call_result", {"call_id": ref, "max_chars": 8000}, token)
        selection = {"call_id": ref, "fields": ["data.email"]}
        first = await _call_tool(client, "call_result", {**selection, "max_chars": 12}, token)
        last = await _call_tool(client, "call_result", {**selection, "offset": first["page"]["next_offset"]}, token)
    assert whole["result"]["stored"] and json.loads(whole["result"]["response"]["body_text"]) == raw
    assert whole["result"]["children"] == receipt["children"] and whole["result"]["note"] == receipt["note"]
    assert partial["page"]["next_offset"] == 8000 and "extra" in {e["path"] for e in partial["outline"]["entries"]}
    assert first["page"]["next_offset"] == 12 and last["page"]["next_offset"] is None
    assert last["result"]["request"] is None and last["result"]["served_call_ref"] == f"{ref}:r1"
    assert json.loads(first["result"]["response"]["body_text"] + last["result"]["response"]["body_text"]) == {
        "data": {"email": "ada@example.com"}}
    clients.headers["X-Treg-Token"] = token
    assert seen == ["tomba", "hunter"] and await _balance(clients) == balance


async def test_served_terminal_uses_verified_snapshot_with_request_session_closed(
        clients, dropcontact_platform, r2, monkeypatch):
    monkeypatch.setattr(get_settings(), "platform_providers", "dropcontact")
    monkeypatch.setattr(get_settings(), "archive_body_read_terminal", "r2-first")
    seen = []
    dropcontact_relay(monkeypatch, {"success": True, "data": [{"first_name": "Ada", "last_name": "Example",
        "email": [{"email": "ada@example.com", "qualification": "nominative@pro"}]}]}, seen)
    r = await clients.post(f"/call/{FIND}", json={"first_name": "Ada", "last_name": "Example", "domain": "example.com"},
                           headers={"X-Treg-Route-Prefer": "dropcontact", "X-Treg-Route-Waterfall": "0"})
    assert r.status_code == 200, r.text
    await archive.drain()
    await audit.drain()
    ref = r.headers["X-Treg-Call-Id"]
    path = f"/calls/{ref}/result"
    load = archive.load_terminal_snapshots

    async def check_connection(tasks):
        r2.check_io()
        return await load(tasks)

    monkeypatch.setattr(archive, "load_terminal_snapshots", check_connection)
    before = r2.get_calls
    saved = (await clients.get(path)).json()
    assert saved["stored"] and saved["served_call_ref"] == f"{ref}:r0" and r2.get_calls > before
    text = saved["response"]["body_text"]
    assert json.loads(text) == r.json()["raw"] and saved["request"] is None
    page = (await clients.get(path, params={"offset": 3, "limit": 8})).json()
    assert page["response"]["body_text"] == text[3:11] and page["response"]["next_offset"] == 11
    assert len(seen) == 2
    for status, error, why in (("released", WITHHELD_ERROR, "withheld"), ("released", "", "failed"),
                               ("timed_out", "", "timed out"), ("pending", "", "task_status")):
        async with session_maker() as db:
            task = await db.get(AsyncTaskRecord, saved["served_call_ref"])
            task.status, task.error = status, error
            await db.commit()
        result = (await clients.get(path)).json()
        assert not result["stored"] and result["response"] is None and why in result["note"]


@pytest.mark.parametrize("scope", ["org", "pin", "end_user", "time"])
async def test_visible_parent_cannot_load_an_out_of_scope_served_child(clients, verifiers_on, monkeypatch, scope):
    org = await _org_id(clients)
    ref, _ = await _waterfall(clients, monkeypatch, [])
    path = f"/calls/{ref}/result"
    headers = {}
    if scope == "org":
        other = (await verified_signup(clients, json={"email": "other-team@example.invalid"})).json()["org_id"]
    elif scope == "pin":
        headers["X-Treg-Token"] = await _mint_agent(clients, org, "reader", role="viewer", pinned_tags={"customer": "a"})
    async with session_maker() as db:
        parent = (await db.execute(select(CallRecord).where(CallRecord.call_ref == ref))).scalar_one()
        child = (await db.execute(select(CallRecord).where(CallRecord.call_ref == parent.served_call_ref))).scalar_one()
        if scope == "org":
            child.org_id = other
        elif scope == "pin":
            child.tags = {"customer": "b"}
        elif scope == "end_user":
            user = EndUser(org_id=org, external_id="reader")
            db.add(user)
            await db.flush()
            parent.end_user_id = user.id
            headers["X-Treg-End-User"] = user.external_id
        else:
            child.created_at = parent.created_at + timedelta(seconds=1)
        await db.commit()

    async def must_not_load(*args, **kwargs):
        pytest.fail("loaded an out-of-scope archive")

    monkeypatch.setattr(archive, "resolve_result", must_not_load)
    result = (await clients.get(path, headers=headers)).json()
    assert not result["stored"] and "unavailable" in result["note"]
    assert result["response"] is result["request"] is None and "served_call_ref" not in result
    assert f"{ref}:r1" not in json.dumps(result)


@pytest.mark.parametrize("mode", ["expired", "corrupt", "unlinked"])
async def test_no_substitute_for_the_delivered_answer(clients, verifiers_on, monkeypatch, mode):
    ref, _ = await _waterfall(clients, monkeypatch, [])
    async with session_maker() as db:
        parent = (await db.execute(select(CallRecord).where(CallRecord.call_ref == ref))).scalar_one()
        snapshot = (await db.execute(select(ArchiveSnapshot).where(
            ArchiveSnapshot.content_hash == parent.served_content_hash))).scalar_one()
        if mode == "expired":
            await db.delete(snapshot)
        elif mode == "corrupt":
            snapshot.body, snapshot.enc = b'{"other":"answer"}', None
        else:
            parent.served_content_hash = None
        await db.commit()
    result = (await clients.get(f"/calls/{ref}/result")).json()
    assert len(result["children"]) == 2 and not result["stored"]
    assert ("expired" if mode == "expired" else "unavailable") in result["note"]
    assert result["request"] is result["response"] is None


async def test_routed_answer_rechecks_opt_out_before_projection(clients, verifiers_on, suppression_on, monkeypatch):
    await suppression.warm()
    ref, _ = await _waterfall(clients, monkeypatch, [])
    monkeypatch.setattr(get_settings(), "suppression_answer_mode", "enforce")
    await _block("email", "ada@example.com")
    result = (await clients.get(f"/calls/{ref}/result")).json()
    assert result["note"].startswith("withheld:") and not result["stored"]
    assert result["request"] is result["response"] is None and len(result["children"]) == 2
    token = clients.headers["X-Treg-Token"]
    async with mcp_session(clients) as client:
        reply = await _call_tool(client, "call_result", {"call_id": ref, "fields": ["data.email"]}, token)
    assert reply["page"] is None and reply["result"] == result and "ada@example.com" not in json.dumps(reply)


@pytest.mark.parametrize("model", [CallTask, AsyncTaskRecord])
async def test_only_visible_tasks_signal_pending_when_no_child_was_linked(clients, verifiers_on, monkeypatch, model):
    org = await _org_id(clients)
    pin = await _mint_agent(clients, org, "reader", role="viewer", pinned_tags={"customer": "a"})
    ref, _ = await _waterfall(clients, monkeypatch, [])
    async with session_maker() as db:
        parent = (await db.execute(select(CallRecord).where(CallRecord.call_ref == ref))).scalar_one()
        task = (CallTask(call_id=ref, org_id=org, endpoint_id=FIND, task_id="waiting") if model is CallTask else
                AsyncTaskRecord(call_id=parent.served_call_ref, org_id=org, endpoint_id="hunter.people.email.find",
                                provider="hunter", reserved_micro=1, next_check_at=utcnow_naive()))
        task.tags = {"customer": "b"}
        parent.served_call_ref = parent.served_content_hash = parent.route_cost_hit = None
        db.add(task)
        await db.commit()
    path, headers = f"/calls/{ref}/result", {"X-Treg-Token": pin}
    hidden = (await clients.get(path, headers=headers)).json()
    assert not hidden["stored"] and "child" in hidden["note"] and "miss" not in hidden["note"]
    assert "pending" not in hidden["note"]
    async with session_maker() as db:
        task = await db.get(model, task.call_id)
        task.tags = {"customer": "a"}
        await db.commit()
    visible = (await clients.get(path, headers=headers)).json()
    assert not visible["stored"] and f"task_status(call_id={ref!r})" in visible["note"]
