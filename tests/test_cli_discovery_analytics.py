"""The CLI's searches and gets emit the discovery events MCP emits, with the same properties."""
from __future__ import annotations

import pytest
from sqlalchemy import select

from conftest import drain_background_writes
from test_mcp_catalog_get_analytics import CHILD_ID, _get, _tool
from test_mcp_directory import paired_mcp_session

from treg.application.caller_keys import caller_key
from treg.config import get_settings
from treg.domain.catalog import store
from treg.infra import db
from treg.models import SearchLog

QUERY = "find work email"
CLI = {"X-Treg-Client": "claude-code", "X-Treg-Client-Version": "0.0.0-test", "X-Treg-Session": "task-1"}


async def _only(posthog_events, event: str, source: str) -> dict:
    (captured,) = [e for e in await posthog_events(event) if e["properties"]["source"] == source]
    return captured


async def test_cli_search_and_get_carry_the_mcp_property_set(clients, posthog_events):
    token = clients.headers["X-Treg-Token"]
    (team,) = (await clients.get("/orgs")).json()
    found = await clients.get("/catalog/search", params={"q": QUERY, "engine": "agent"}, headers=CLI)
    got = await clients.get(f"/catalog/endpoints/{CHILD_ID}", headers=CLI)
    assert found.status_code == got.status_code == 200
    async with paired_mcp_session() as client:
        await _tool(client, "/mcp/", token, "catalog_search", {"query": QUERY})
        await _get(client, token, CHILD_ID)

    for event in ("catalog_search_called", "catalog_get_called"):
        cli, mcp = await _only(posthog_events, event, "cli"), await _only(posthog_events, event, "mcp")
        assert cli["properties"].keys() == mcp["properties"].keys()
        assert cli["distinct_id"] == mcp["distinct_id"] == caller_key(token)
        props = cli["properties"]
        assert props["team"] == mcp["properties"]["team"] == team["slug"] and "$groups" not in props
        assert (props["session"], props["mcp_caller"], props["auth_kind"]) == ("task-1", None, "identity")
        assert props["$process_person_profile"] is False

    search = (await _only(posthog_events, "catalog_search_called", "cli"))["properties"]
    rows = found.json()["results"]
    cat = store.load()
    assert search["outcome"] == "ok" and search["shown"] == len(rows)
    assert search["shown_endpoint_ids"] == [row["id"] for row in rows][:25]
    assert search["shown_jobs"] == list(dict.fromkeys(cat.by_id[row["id"]]["capability"] for row in rows))[:25]
    assert len(search["search_id"]) == 16 and "search_id" not in found.text

    lookup = (await _only(posthog_events, "catalog_get_called", "cli"))["properties"]
    assert (lookup["outcome"], lookup["status_code"], lookup["endpoint_id"]) == ("ok", 200, CHILD_ID)
    assert lookup["capability"] == cat.by_id[CHILD_ID]["capability"]
    assert lookup["siblings_count"] == len(got.json()["siblings"])


async def test_cli_search_id_matches_its_searchlog_row(clients, monkeypatch, posthog_events):
    settings = get_settings()
    monkeypatch.setattr(settings, "search_experiment", "shadow")
    monkeypatch.setattr(settings, "typesafe_api_key", "unused-with-no-candidates")
    query = "zzqqxxvvttrr"
    assert not store.candidates(query, store.load(), 1)
    (team,) = (await clients.get("/orgs")).json()
    found = await clients.get("/catalog/search", params={"q": query, "engine": "agent"}, headers=CLI)
    assert found.status_code == 200 and found.json()["results"] == []
    props = (await _only(posthog_events, "catalog_search_called", "cli"))["properties"]
    await drain_background_writes()
    async with db.session_maker() as sql:
        (row,) = (await sql.execute(select(SearchLog))).scalars().all()
    assert (row.search_id, row.source, row.arm) == (props["search_id"], "cli", props["arm"])
    assert props["outcome"] == "empty" and props["baseline_empty"] is True and props["team"] == team["slug"]
    assert (props["judge_ms"], props["judge_error"]) == (row.judge_ms, row.judge_error)
    assert await posthog_events("catalog_search_judged") == []


@pytest.mark.parametrize("path,outcome,status", [
    ("/catalog/endpoints/no.such.endpoint", "unknown", 404),
    ("/catalog/search?q=x&sort=sideways", "invalid_option", 400),
])
async def test_cli_refusals_are_recorded(clients, posthog_events, path, outcome, status):
    response = await clients.get(path, headers=CLI)
    assert response.status_code == status
    event = "catalog_get_called" if "endpoints" in path else "catalog_search_called"
    props = (await _only(posthog_events, event, "cli"))["properties"]
    assert props["outcome"] == outcome and props["session"] == "task-1"


async def test_anonymous_cli_search_names_no_team(clients, posthog_events):
    anonymous = {k: v for k, v in clients.headers.items() if k.lower() != "x-treg-token"}
    response = await clients.get("/catalog/search", params={"q": QUERY}, headers=CLI)
    assert response.status_code == 200
    clients.headers.clear()
    clients.headers.update(anonymous)
    assert (await clients.get("/catalog/search", params={"q": QUERY}, headers=CLI)).status_code == 200
    signed_in, anon = [e for e in await posthog_events("catalog_search_called")]
    assert signed_in["properties"]["team"] and anon["properties"]["team"] is None
    assert anon["distinct_id"] == "anonymous" and anon["properties"]["auth_kind"] == "anonymous"


async def test_only_the_cli_is_recorded(clients, posthog_events):
    assert (await clients.get("/catalog/search", params={"q": QUERY})).status_code == 200
    assert (await clients.get(f"/catalog/endpoints/{CHILD_ID}")).status_code == 200
    assert await posthog_events("catalog_search_called") == await posthog_events("catalog_get_called") == []
