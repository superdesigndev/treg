"""The price output experiments (`routers.views.prices`): `routed_price=typical_p90` shows a routed row's
typical and p90 cost per successful call across teams, `price_units=per_1k` a price under $0.1 per 1K
units. Each arm reads on catalog search and get, CLI and MCP; the control arm and no arm read as
before; numeric price fields never change."""
from __future__ import annotations

import copy
import csv
import json
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from sqlalchemy import event as sql_event

from conftest import verified_signup
from test_cli_discovery_analytics import CLI
from test_daily_free_catalog import FETCHIN, sponsor  # noqa: F401
from test_marketplace_call import platform_on  # noqa: F401
from test_mcp_catalog_get_analytics import _get, _tool
from test_mcp_directory import paired_mcp_session
from test_routed_cost import _fold, _parent_row
from test_routing import ROUTED, enrichment_on  # noqa: F401
from treg import mcp
from treg.api import app
from treg.application import output_experiments as ox
from treg.config import get_settings
from treg.domain.catalog import stats
from treg.domain.identity import session
from treg.infra import db
from treg.routers.views import prices

QUERY = "find work email"
TYPICAL, P90 = "~$0.01/successful call (p90 $0.014, last 7 days)", "~$10/1K successful calls (p90 $14, last 7 days)"


def _arms(routed: str | None = None, units: str | None = None) -> str:
    """A config dealing every caller into `routed` and `units`; None leaves that factor out."""
    config = {}
    if routed:
        config["routed_price"] = {"arms": {"control": 100 * (routed == "control"),
                                           "typical_p90": 100 * (routed == "typical_p90")}, "salt": "price-1"}
    if units:
        config["price_units"] = {"arms": {"control": 100 * (units == "control"),
                                          "per_1k": 100 * (units == "per_1k")}, "salt": "price-2"}
    return json.dumps(config) if config else ""


async def _seed_costs(*, teams: int = 11, reaches_back: bool = True) -> None:
    """Team i is charged $0.005 + $0.001*i per successful call, three each, a day ago: a median of
    $0.01 and a p90 of $0.014 across eleven teams. `reaches_back` adds a row before the window."""
    for i in range(teams):
        await _parent_row(1000 + i, ago=timedelta(days=1), hit=True, charged=5_000 + 1_000 * i, n=3)
    if reaches_back:
        await _parent_row(999, ago=timedelta(days=9), hit=True, charged=5_000)
    await _fold()


@pytest.fixture
async def caller(clients, enrichment_on):
    account = (await verified_signup(clients, json={"email": "price-arms@example.test"})).json()
    reader = app.state.endpoint_observation_reader
    mcp.configure_endpoint_observation_reader(reader)
    try:
        yield account
    finally:
        mcp.clear_endpoint_observation_reader(reader)


async def _answers(clients, account) -> dict:
    """What one caller reads: the CLI search and get pages and the MCP search and get results (the
    text block and structuredContent), after the observation caches have settled."""
    token = session.make_identity(account["id"])
    cli = CLI | {"X-Treg-Token": token, "X-Treg-Org": account["org"], "X-Treg-View": "1"}

    async def once() -> dict:
        search = await clients.get("/catalog/search", params={"q": QUERY}, headers=cli)
        get = await clients.get(f"/catalog/endpoints/{ROUTED}", headers=cli)
        async with paired_mcp_session() as client:
            mcp_search = await _tool(client, "/mcp/", token, "catalog_search", {"query": QUERY}, modern=True)
            mcp_get = await _get(client, token, ROUTED, modern=True)
        return {"cli_search": search.json()["text"], "cli_get": get.json()["text"],
                "mcp_search": mcp_search, "mcp_get": mcp_get}

    await once()
    await app.state.endpoint_observation_reader.wait_for_idle()
    return await once()


def _row(answer: dict, endpoint_id: str) -> dict:
    return next(r for r in answer["mcp_search"][0]["results"] if r["endpoint_id"] == endpoint_id)


def _cli_row(text: str, endpoint_id: str) -> str:
    return next(line for line in text.splitlines() if line.strip().startswith(endpoint_id + ","))


def _cli_prices(text: str) -> dict[str, str]:
    """The CLI search page's price column, by id."""
    rows = [line.strip() for line in text.splitlines() if line.startswith("  ") and "," in line]
    return {cells[0]: cells[2] for cells in csv.reader(rows) if len(cells) >= 4}


def _without_price(answer: dict) -> dict:
    """The MCP answers with the printed prices, all a price arm may change, taken out."""
    out = copy.deepcopy(answer)
    for body in out["mcp_search"]:
        for row in body["results"]:
            row.pop("price", None)
    for body in out["mcp_get"]:
        for shown in (body["endpoint"], *body["endpoint"].get("routes", [])):
            shown.pop("price", None)
    return {"mcp_search": out["mcp_search"], "mcp_get": out["mcp_get"]}


def _same_text_on_both_surfaces(answer: dict) -> None:
    """Every MCP row says `price` in the words the CLI prints for that row, in text and in
    structuredContent alike."""
    cli = _cli_prices(answer["cli_search"])
    text, structured = (body["results"] for body in answer["mcp_search"])
    assert all(row["price"] for row in text) and [r["price"] for r in text] == [r["price"] for r in structured]
    shared = [row for row in text if row["endpoint_id"] in cli]
    assert shared and all(row["price"] == cli[row["endpoint_id"]] for row in shared)
    keys = list(text[0])
    assert keys[keys.index("usd_per_call") + 1] == "price"


async def test_the_control_arm_and_no_arm_read_the_same_on_both_surfaces(caller, clients, monkeypatch):
    await _seed_costs()
    seen = []
    for config in ("", _arms("control", "control"), _arms("control"), _arms(units="control")):
        monkeypatch.setattr(get_settings(), "output_experiments", config)
        seen.append(await _answers(clients, caller))
    assert all(answer == seen[0] for answer in seen[1:])
    assert "~$" not in seen[0]["cli_search"] and "/1K" not in seen[0]["cli_search"]
    assert _cli_prices(seen[0]["cli_search"])[ROUTED] == "$0.00099/success"
    assert not any("price" in row for row in seen[0]["mcp_search"][0]["results"])


async def test_typical_p90_shows_the_routed_price_and_keeps_every_number(caller, clients, monkeypatch):
    await _seed_costs()
    monkeypatch.setattr(get_settings(), "output_experiments", "")
    control = await _answers(clients, caller)
    monkeypatch.setattr(get_settings(), "output_experiments", _arms("typical_p90"))
    shown = await _answers(clients, caller)

    assert _cli_prices(shown["cli_search"])[ROUTED] == TYPICAL
    assert f"price: \"{TYPICAL}\"" in shown["cli_get"]
    assert _row(shown, ROUTED)["price"] == TYPICAL
    assert shown["mcp_get"][0]["endpoint"]["price"] == shown["mcp_get"][1]["endpoint"]["price"] == TYPICAL
    _same_text_on_both_surfaces(shown)
    assert _without_price(shown) == _without_price(control), "price is the one field added"
    assert ({i: p for i, p in _cli_prices(shown["cli_search"]).items() if i != ROUTED}
            == {i: p for i, p in _cli_prices(control["cli_search"]).items() if i != ROUTED})


@pytest.mark.parametrize("seed", [{"reaches_back": False}, {"teams": 9}], ids=["not-a-whole-window", "thin"])
async def test_a_row_without_a_whole_window_or_a_spread_keeps_its_control_price(caller, clients, monkeypatch, seed):
    await _seed_costs(**seed)
    monkeypatch.setattr(get_settings(), "output_experiments", "")
    control = await _answers(clients, caller)
    monkeypatch.setattr(get_settings(), "output_experiments", _arms("typical_p90"))
    shown = await _answers(clients, caller)
    assert (shown["cli_search"], shown["cli_get"]) == (control["cli_search"], control["cli_get"])
    assert _without_price(shown) == _without_price(control)
    assert _row(shown, ROUTED)["price"] == "$0.00099/success", "the arm still says the price, as control prints it"
    _same_text_on_both_surfaces(shown)


async def test_per_1k_shows_small_prices_per_1k_units_beside_unchanged_numbers(caller, clients, monkeypatch):
    await _seed_costs()
    monkeypatch.setattr(get_settings(), "output_experiments", "")
    control = await _answers(clients, caller)
    monkeypatch.setattr(get_settings(), "output_experiments", _arms(units="per_1k"))
    shown = await _answers(clients, caller)

    cli = _cli_prices(shown["cli_search"])
    assert cli[ROUTED] == cli["crawl4ai.people.email.find"] == "$0.99/1K successful calls"
    assert 'price: "variable, $0.00099–$0.218 per hit"' in shown["cli_get"], "a routed get's range is control text"
    assert _row(shown, "crawl4ai.people.email.find")["price"] == "$0.99/1K successful calls"
    assert shown["mcp_get"][0]["endpoint"]["price"] == "variable, $0.00099–$0.218 per hit"
    _same_text_on_both_surfaces(shown)
    assert _without_price(shown) == _without_price(control)


async def test_both_factors_compose(caller, clients, monkeypatch):
    await _seed_costs()
    monkeypatch.setattr(get_settings(), "output_experiments", _arms("typical_p90", "per_1k"))
    shown = await _answers(clients, caller)
    assert _cli_prices(shown["cli_search"])[ROUTED] == _row(shown, ROUTED)["price"] == P90
    assert f"price: \"{P90}\"" in shown["cli_get"] and shown["mcp_get"][0]["endpoint"]["price"] == P90
    assert _row(shown, "crawl4ai.people.email.find")["price"] == "$0.99/1K successful calls"
    _same_text_on_both_surfaces(shown)


async def test_events_carry_the_price_arms_and_reading_them_costs_no_database_or_http(
        caller, clients, monkeypatch, posthog_events):
    await _seed_costs()
    token = session.make_identity(caller["id"])
    statements, sent = [], []
    original_send = httpx.AsyncClient.send

    async def record_send(client, request, **kwargs):
        if request.url.host != "localhost":
            sent.append(request.url.path)
        return await original_send(client, request, **kwargs)

    def record_sql(_conn, _cursor, statement, *_args):
        statements.append(statement)

    async def measured() -> tuple[int, list[str]]:
        await _answers(clients, caller)
        statements.clear()
        sent.clear()
        await _answers(clients, caller)
        return len(statements), sent.copy()

    engines = {engine.sync_engine for engine in db._engines}
    monkeypatch.setattr(httpx.AsyncClient, "send", record_send)
    for engine in engines:
        sql_event.listen(engine, "before_cursor_execute", record_sql)
    try:
        monkeypatch.setattr(get_settings(), "output_experiments", "")
        baseline = await measured()
        monkeypatch.setattr(get_settings(), "output_experiments", _arms("typical_p90", "per_1k"))
        assert await measured() == baseline
    finally:
        for engine in engines:
            sql_event.remove(engine, "before_cursor_execute", record_sql)
    events = [e for name in ("catalog_search_called", "catalog_get_called") for e in await posthog_events(name)]
    dealt = [e for e in events if "exp_routed_price" in e["properties"]]
    assert {e["properties"]["source"] for e in dealt} == {"cli", "mcp"}
    assert {(e["properties"]["exp_routed_price"], e["properties"]["exp_price_units"]) for e in dealt} == {
        ("typical_p90", "per_1k")}
    assert ox.arms(token) == {"routed_price": "typical_p90", "price_units": "per_1k"}


def _routed_cost(median: int | None, p90: int | None, *, window: int = 7, first_ago: int = 9) -> dict:
    at = datetime.now(timezone.utc).replace(tzinfo=None)
    return {"cost_per_success_median_micro": median, "cost_per_success_p90_micro": p90,
            "distribution_window_days": window if median is not None else None,
            "distribution_window_start": stats.window_days(at, days=window) if median is not None else None,
            "first_day": (at - timedelta(days=first_ago)).strftime("%Y-%m-%d"),
            "computed_at": at.isoformat(timespec="seconds") + "Z"}


@pytest.mark.parametrize("cost,routed,units,text", [
    (_routed_cost(4_210, 9_870), "typical_p90", None, "~$0.00421/successful call (p90 $0.00987, last 7 days)"),
    (_routed_cost(4_210, 9_870), "typical_p90", "per_1k", "~$4.21/1K successful calls (p90 $9.87, last 7 days)"),
    (_routed_cost(3_000, 8_000), "typical_p90", "per_1k", "~$3/1K successful calls (p90 $8, last 7 days)"),
    (_routed_cost(420, 1_330), "typical_p90", "per_1k", "~$0.42/1K successful calls (p90 $1.33, last 7 days)"),
    (_routed_cost(120_000, 300_000, window=30, first_ago=31), "typical_p90", "per_1k",
     "~$0.12/successful call (p90 $0.3, last 30 days)"),
    (_routed_cost(4_210, 9_870, first_ago=6), "typical_p90", None, None),     # the rows start inside the window
    (_routed_cost(None, None), "typical_p90", None, None),                     # no spread
    (_routed_cost(4_210, 9_870), "control", "per_1k", None),
])
def test_the_routed_price_reads_as_tested(cost, routed, units, text):
    shown = prices.prices({"routed_price": routed} | ({"price_units": units} if units else {}), {ROUTED: cost})
    assert shown.routed_text(ROUTED) == text


@pytest.mark.parametrize("before,after", [
    ("$0.00018/success", "$0.18/1K successful calls"),
    ("$0.00124/call", "$1.24/1K calls"),
    ("$0.00038/result", "$0.38/1K results"),
    ("$0.000527/success", "$0.527/1K successful calls"),
    ("$0.0019-$0.095/row", "$1.9-$95/1K rows"),
    ("$0.276/success", "$0.276/success"),
    ("$0.05-$0.2/call", "$0.05-$0.2/call"),
    ("free", "free"),
    ("variable", "variable"),
    ("50/50 daily free left, then $0.00095/success", "50/50 daily free left, then $0.95/1K successful calls"),
    ("$0.0064/technology", "$6.4/1K technologies"),
    ("$0.0245/started 10 emails", "$0.0245/started 10 emails"),
    ("$0.0001/s", "$0.0001/s"),
])
def test_per_1k_text_reads_as_tested(before, after):
    assert prices.prices({"price_units": "per_1k"}).text(before) == after
    assert prices.prices({"price_units": "control"}).text(before) == before


async def test_a_daily_free_row_names_the_same_price_on_both_surfaces(caller, clients, monkeypatch, sponsor):
    monkeypatch.setattr(get_settings(), "output_experiments", _arms(units="per_1k"))
    token = session.make_identity(caller["id"])
    cli = CLI | {"X-Treg-Token": token, "X-Treg-Org": caller["org"], "X-Treg-View": "1"}
    query = "fetchinio linkedin profile"
    page = (await clients.get("/catalog/search", params={"q": query}, headers=cli)).json()["text"]
    async with paired_mcp_session() as client:
        out, _ = await _tool(client, "/mcp/", token, "catalog_search", {"query": query}, modern=True)
    row = next(r for r in out["results"] if r["endpoint_id"] == FETCHIN)
    assert row["price"] == "$1.5/1K calls"
    assert row["daily_free"] == _cli_prices(page)[FETCHIN] == "99/100 daily free left (sponsored by Acme), then $1.5/1K calls"


async def test_the_frozen_v2_connector_never_shows_a_price_arm(caller, clients, monkeypatch):
    await _seed_costs()
    token = session.make_identity(caller["id"])

    async def v2() -> list:
        async with paired_mcp_session() as client:
            return [await _tool(client, "/mcp/v2/", token, "catalog_search", {"query": QUERY}),
                    await _get(client, token, ROUTED, path="/mcp/v2/")]

    await v2()
    await app.state.endpoint_observation_reader.wait_for_idle()
    seen = []
    for config in ("", _arms("typical_p90", "per_1k")):
        monkeypatch.setattr(get_settings(), "output_experiments", config)
        seen.append(await v2())
    assert seen[0] == seen[1]
