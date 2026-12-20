"""The CLI's searches and gets emit the discovery events MCP emits, with the same properties."""
from __future__ import annotations

import httpx
import pytest
from sqlalchemy import event as sql_event, select

from conftest import OUTPUT_AA as AA, drain_background_writes, verified_signup
from test_mcp_catalog_get_analytics import CHILD_ID, _get, _tool
from test_catalog_find import _abstain, _fake_v2
from test_mcp_directory import paired_mcp_session

from treg.api import app
from treg.application import catalog_find, discovery_events, output_experiments
from treg.application.caller_keys import caller_key
from treg.config import get_settings
from treg.domain.catalog import store
from treg.domain.identity import session
from treg.infra import db, judge as judge_infra
from treg.models import SearchLog
from treg.routers.sponsored import _Credential, callers_of
from treg.routers.views import catalog as catalog_views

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
    assert lookup["requested_limit"] is None and lookup["routed_providers_truncated"] is None


async def test_cli_routed_get_records_the_rendered_limit_hint(clients, posthog_events):
    path = "/catalog/endpoints/treg.x.user.profile"
    raw = await clients.get(path, params={"limit": 1}, headers=CLI)
    assert raw.status_code == 200
    routing = raw.json()["routing"]
    plan_count = len(routing["plan"])
    total = plan_count + len(routing["also"])
    assert total > plan_count
    cases = [
        (None, None, True), (plan_count, plan_count, True), (total, total, False),
        (-1, None, True), (0, None, True), (1000, 1000, False), (9999, None, False),
    ]
    for limit, _, truncated in cases:
        params = {} if limit is None else {"limit": limit}
        response = await clients.get(path, params=params, headers=CLI | {"X-Treg-View": "1"})
        assert response.status_code == 200
        page = response.json()
        assert catalog_views.routed_providers_truncated(page["data"]["routing"], limit) is truncated
        assert (f"--limit {total} " in page["text"]) is truncated

    raw_event, *view_events = await posthog_events("catalog_get_called")
    props = raw_event["properties"]
    assert props["requested_limit"] == 1 and props["routed_providers_truncated"] is False
    for captured, (_, requested, truncated) in zip(view_events, cases, strict=True):
        props = captured["properties"]
        assert props["requested_limit"] == requested and props["routed_providers_truncated"] is truncated


async def test_cli_capability_view_records_routed_limit_and_truncation(clients, posthog_events):
    raw = await clients.get("/catalog/endpoints/treg.x.user.profile", headers=CLI)
    assert raw.status_code == 200
    routing = raw.json()["routing"]
    total = len(routing["plan"]) + len(routing["also"])
    cases = [(None, None, True), (1, 1, True), (total, total, False), (9999, None, False)]
    for limit, _, truncated in cases:
        params = {} if limit is None else {"limit": limit}
        response = await clients.get("/catalog/endpoints/x.user.profile", params=params,
                                     headers=CLI | {"X-Treg-View": "1"})
        assert response.status_code == 200
        page = response.json()
        assert page["data"]["endpoint"]["id"] == "treg.x.user.profile"
        assert (f"--limit {total} " in page["text"]) is truncated

    events = [event["properties"] for event in (await posthog_events("catalog_get_called"))[1:]]
    ok_events = [props for props in events if props["outcome"] == "ok"]
    assert len(ok_events) == len(cases)
    for props, (_, requested, truncated) in zip(ok_events, cases, strict=True):
        assert props["endpoint_id"] == "treg.x.user.profile"
        assert props["requested_limit"] == requested and props["routed_providers_truncated"] is truncated


async def test_cli_search_id_matches_its_searchlog_row(clients, monkeypatch, posthog_events):
    settings = get_settings()
    monkeypatch.setattr(settings, "search_experiment", "v2")
    monkeypatch.setattr(settings, "typesafe_api_key", "test-key")
    monkeypatch.setattr(judge_infra, "judge", _abstain)
    query = "zzqqxxvvttrr"
    assert not store.candidates(query, store.load(), 1)
    (team,) = (await clients.get("/orgs")).json()
    found = await clients.get("/catalog/search", params={"q": query, "engine": "agent"}, headers=CLI)
    assert found.status_code == 200 and found.json()["results"] == []
    props = (await _only(posthog_events, "catalog_search_called", "cli"))["properties"]
    await drain_background_writes()
    async with db.session_maker() as sql:
        (row,) = (await sql.execute(select(SearchLog))).scalars().all()
    assert (row.search_id, row.source, row.engine) == (props["search_id"], "cli", "v2") and "arm" not in props
    assert props["outcome"] == "empty" and props["baseline_empty"] is True and props["team"] == team["slug"]
    assert (props["judge_ms"], props["judge_error"]) == (row.judge_ms, row.judge_error)
    assert await posthog_events("catalog_search_judged") == []


SCORES = {"judge_top_fit", "judge_kept", "judge_name_p", "judge_platform", "judge_platform_conf"}


async def _search_on_both(clients, posthog_events, query: str = QUERY) -> list[dict]:
    """The event properties of one search on the CLI and one on MCP."""
    found = await clients.get("/catalog/search", params={"q": query, "engine": "agent"}, headers=CLI)
    assert found.status_code == 200
    async with paired_mcp_session() as client:
        await _tool(client, "/mcp/", clients.headers["X-Treg-Token"], "catalog_search", {"query": query})
    return [(await _only(posthog_events, "catalog_search_called", source))["properties"] for source in ("cli", "mcp")]


def _judge_with(monkeypatch, judge, **settings):
    for name, value in {"search_experiment": "v2", "typesafe_api_key": "test-key", **settings}.items():
        monkeypatch.setattr(get_settings(), name, value)
    monkeypatch.setattr(judge_infra, "judge", judge)


@pytest.mark.parametrize("fits,platform,verdict,top_fit,kept", [
    ({"people.email.find": 0.92346, "companies.emails.list": 0.4, "people.enrich": 0.39996}, "people", "strong", 0.92346, 2),
    ({"people.email.find": 0.39996}, "none", "none", 0.39996, 0),
])
async def test_a_judged_search_carries_the_judges_scores(
    clients, monkeypatch, posthog_events, fits, platform, verdict, top_fit, kept,
):
    _judge_with(monkeypatch, _fake_v2(fits, name=0.79996, plat=(platform, 0.87654)))
    for props in await _search_on_both(clients, posthog_events):
        assert props["verdict"] == verdict and props["judge_error"] is None
        assert {name: props.get(name) for name in SCORES} == {
            "judge_top_fit": top_fit, "judge_kept": kept, "judge_name_p": 0.79996,
            "judge_platform": platform, "judge_platform_conf": 0.877}


async def test_a_judge_given_no_unit_reports_no_top_fit(clients, monkeypatch, posthog_events):
    _judge_with(monkeypatch, _fake_v2({}, plat=("none", 0.9)))
    for props in await _search_on_both(clients, posthog_events, "zzqqxxvvttrr"):
        assert props["judge_kept"] == 0 and SCORES - props.keys() == {"judge_top_fit"}


async def test_a_failure_reading_the_scores_never_fails_the_search(clients, monkeypatch, posthog_events):
    def fail(*_args):
        raise RuntimeError("no scores")

    _judge_with(monkeypatch, _fake_v2({"people.email.find": 0.9}))
    monkeypatch.setattr(discovery_events, "judge_scores", fail)
    cli = await clients.get("/catalog/search", params={"q": QUERY, "engine": "agent"}, headers=CLI)
    assert cli.status_code == 200 and cli.json()["verdict"] == "strong" and cli.json()["results"]
    async with paired_mcp_session() as client:
        out, _ = await _tool(client, "/mcp/", clients.headers["X-Treg-Token"], "catalog_search", {"query": QUERY})
    assert out["verdict"] == "strong" and out["results"]
    assert await posthog_events("catalog_search_called") == []


@pytest.mark.parametrize("probs,scores", [
    ([None, 0.5], {"judge_top_fit": 0.5, "judge_kept": 0}),
    ([None], {"judge_kept": 0}),
    (None, {}),
])
def test_scores_leave_out_what_the_judge_did_not_give(probs, scores):
    found = catalog_find.Found(catalog_find.NONE, judge_infra.Judgement(probs=probs, ms=1), [])
    assert discovery_events.judge_scores(found) == scores


@pytest.mark.parametrize("settings,judge_error", [
    ({"search_experiment": "off"}, None),
    ({"search_judge_max_per_caller_hour": 0}, "rate_limited"),
    ({}, "timeout"),
])
async def test_a_search_no_judge_answered_carries_no_scores(
    clients, monkeypatch, posthog_events, settings, judge_error,
):
    _judge_with(monkeypatch, _abstain if judge_error == "timeout" else _fake_v2({"people.email.find": 0.9}), **settings)
    for props in await _search_on_both(clients, posthog_events):
        assert props["judge_error"] == judge_error and not SCORES & props.keys()


@pytest.mark.parametrize("path,outcome,status", [
    ("/catalog/endpoints/no.such.endpoint?limit=2", "unknown", 404),
    ("/catalog/search?q=x&sort=sideways", "invalid_option", 400),
])
async def test_cli_refusals_are_recorded(clients, posthog_events, path, outcome, status):
    response = await clients.get(path, headers=CLI)
    assert response.status_code == status
    event = "catalog_get_called" if "endpoints" in path else "catalog_search_called"
    props = (await _only(posthog_events, event, "cli"))["properties"]
    assert props["outcome"] == outcome and props["session"] == "task-1"
    if event == "catalog_get_called":
        assert props["requested_limit"] == 2 and props["routed_providers_truncated"] is None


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


async def _unpinned(clients) -> tuple[dict, dict]:
    """A signed-in CLI whose token names no team, so only a lookup could find it."""
    account = (await verified_signup(clients, json={"email": "cli-budget@example.test"})).json()
    token = session.make_identity(account["id"])
    assert not session.read_identity_claims(token).get("org")
    return account, CLI | {"X-Treg-Token": token, "X-Treg-Org": account["org"]}


async def test_cli_events_cost_no_database_or_http_work(clients, monkeypatch, posthog_events):
    _, headers = await _unpinned(clients)
    headers |= {"X-Treg-View": "1"}             # the binary CLI's request, the one dealt into experiments
    statements, sent = [], []
    original_send = httpx.AsyncClient.send

    async def record_send(client, request, **kwargs):
        sent.append(request.url.path)
        return await original_send(client, request, **kwargs)

    def record_sql(_conn, _cursor, statement, *_args):
        statements.append(statement)

    async def measured() -> tuple[int, list[str]]:
        statements.clear()
        sent.clear()
        assert (await clients.get("/catalog/search", params={"q": QUERY, "engine": "agent"},
                                  headers=headers)).status_code == 200
        assert (await clients.get(f"/catalog/endpoints/{CHILD_ID}", headers=headers)).status_code == 200
        return len(statements), sent.copy()

    engines = {engine.sync_engine for engine in db._engines}
    monkeypatch.setattr(httpx.AsyncClient, "send", record_send)
    for engine in engines:
        sql_event.listen(engine, "before_cursor_execute", record_sql)
    try:
        with monkeypatch.context() as off:
            off.setattr(get_settings(), "posthog_key", "")
            await measured()
            baseline = await measured()
            assert await measured() == baseline
        monkeypatch.setattr(get_settings(), "output_experiments", AA)   # dealing the arms reads nothing either
        assert await measured() == baseline
    finally:
        for engine in engines:
            sql_event.remove(engine, "before_cursor_execute", record_sql)
    events = [e for name in ("catalog_search_called", "catalog_get_called") for e in await posthog_events(name)]
    assert len(events) == 2 and all(e["properties"]["team"] is None for e in events)
    assert all(e["properties"]["session"] == "task-1" for e in events)
    assert {e["properties"]["exp_aa"] for e in events} == {output_experiments.arms(headers["X-Treg-Token"])["aa"]}


async def test_cli_events_take_a_team_the_sponsored_cache_kept(clients, posthog_events):
    account, headers = await _unpinned(clients)
    await callers_of(app).get_for(_Credential(headers["X-Treg-Token"], account["org"], ""))
    assert (await clients.get(f"/catalog/endpoints/{CHILD_ID}", headers=headers)).status_code == 200
    (captured,) = await posthog_events("catalog_get_called")
    assert captured["properties"]["team"] == account["org"]
