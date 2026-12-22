"""The price output experiments (`routers.views.prices`): `routed_price=typical_p90` shows a routed row's
typical and p90 cost per successful call across teams, `price_units=per_1k` every price of an answer per
1K units when their median is under $0.1. Each arm reads on catalog search and get, CLI and MCP; the control arm and no arm read as
before; numeric price fields never change."""
from __future__ import annotations

import copy
import csv
import json
import re
from datetime import datetime, timedelta, timezone
from statistics import median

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
from treg.routers.views import catalog as catalog_views, prices

QUERY = "find work email"
PHONE = "treg.people.phone.find"
TYPICAL, P90 = "~$0.01/success (p90 $0.014)", "~$10/1K successes (p90 $14)"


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


async def _seed_costs(*, teams: int = 11, reaches_back: bool = True, endpoint_id: str = ROUTED) -> None:
    """Team i is charged $0.005 + $0.001*i per successful call, three each, a day ago: a median of
    $0.01 and a p90 of $0.014 across eleven teams. `reaches_back` adds a row before the window."""
    for i in range(teams):
        await _parent_row(1000 + i, ago=timedelta(days=1), hit=True, charged=5_000 + 1_000 * i, n=3,
                          endpoint_id=endpoint_id)
    if reaches_back:
        await _parent_row(999, ago=timedelta(days=9), hit=True, charged=5_000, endpoint_id=endpoint_id)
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


async def _answers(clients, account, *, query: str = QUERY, endpoint_id: str = ROUTED) -> dict:
    """What one caller reads: the CLI search and get pages and the MCP search and get results (the
    text block and structuredContent), after the observation caches have settled."""
    token = session.make_identity(account["id"])
    cli = CLI | {"X-Treg-Catalog-Output": "text", "X-Treg-Token": token, "X-Treg-Org": account["org"], "X-Treg-View": "1"}

    async def once() -> dict:
        search = await clients.get("/catalog/search", params={"q": query}, headers=cli)
        get = await clients.get(f"/catalog/endpoints/{endpoint_id}", headers=cli)
        async with paired_mcp_session() as client:
            mcp_search = await _tool(client, "/mcp/", token, "catalog_search", {"query": query}, modern=True)
            mcp_get = await _get(client, token, endpoint_id, modern=True)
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


def _get_prices(text: str) -> list[str]:
    """Every price a CLI `catalog get` page prints in a price line or a price column."""
    return [line for line in text.splitlines() if re.match(r"(price|overflow_price|daily_free): |  [a-z0-9-]+\.", line)]


PER_1K = re.compile(r"\$[\d.]+\+?/1K [A-Za-z_]+")
PER_UNIT = re.compile(r"(?<!\(~)\$[\d.]+\+?/(?!s\b|1K )[A-Za-z_]+(?!\s*\w)")


def _units(prices_shown) -> set[str]:
    """Which of the two ways of naming a unit these prices use."""
    return {name for price in prices_shown for name, how in (("per 1K", PER_1K), ("per unit", PER_UNIT))
            if how.search(price)}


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
    assert _cli_prices(seen[0]["cli_search"])[ROUTED] == "variable"
    assert not any("price" in row for row in seen[0]["mcp_search"][0]["results"])


async def test_typical_p90_shows_the_routed_price_and_keeps_every_number(caller, clients, monkeypatch):
    await _seed_costs()
    monkeypatch.setattr(get_settings(), "output_experiments", "")
    control = await _answers(clients, caller)
    monkeypatch.setattr(get_settings(), "output_experiments", _arms("typical_p90"))
    shown = await _answers(clients, caller)

    assert _cli_prices(shown["cli_search"])[ROUTED] == TYPICAL
    assert f"price: {TYPICAL}\n" in shown["cli_get"]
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
    assert _row(shown, ROUTED)["price"] == "variable", "the arm still says the price, as control prints it"
    _same_text_on_both_surfaces(shown)


async def test_per_1k_shows_small_prices_per_1k_units_beside_unchanged_numbers(caller, clients, monkeypatch):
    await _seed_costs()
    monkeypatch.setattr(get_settings(), "output_experiments", "")
    control = await _answers(clients, caller)
    monkeypatch.setattr(get_settings(), "output_experiments", _arms(units="per_1k"))
    shown = await _answers(clients, caller)

    cli = _cli_prices(shown["cli_search"])
    assert cli[ROUTED] == "variable"
    assert cli["crawl4ai.people.email.find"] == "$0.99/1K successes"
    assert 'price: "variable, $0.00099–$0.218 per hit"' in shown["cli_get"], "a routed get's range is control text"
    assert _row(shown, "crawl4ai.people.email.find")["price"] == "$0.99/1K successes"
    assert shown["mcp_get"][0]["endpoint"]["price"] == "variable, $0.00099–$0.218 per hit"
    _same_text_on_both_surfaces(shown)
    assert _without_price(shown) == _without_price(control)


async def test_both_factors_compose(caller, clients, monkeypatch):
    await _seed_costs()
    monkeypatch.setattr(get_settings(), "output_experiments", _arms("typical_p90", "per_1k"))
    shown = await _answers(clients, caller)
    assert _cli_prices(shown["cli_search"])[ROUTED] == _row(shown, ROUTED)["price"] == P90
    assert f"price: {P90}\n" in shown["cli_get"] and shown["mcp_get"][0]["endpoint"]["price"] == P90
    assert _row(shown, "crawl4ai.people.email.find")["price"] == "$0.99/1K successes"
    _same_text_on_both_surfaces(shown)


async def test_a_page_of_mostly_small_prices_shows_every_price_per_1k(caller, clients, monkeypatch):
    """Its large prices too, on search and on get, whose routes and other providers count as its page."""
    await _seed_costs()
    monkeypatch.setattr(get_settings(), "output_experiments", "")
    control = await _answers(clients, caller)
    large = {i for i, p in _cli_prices(control["cli_search"]).items()
             if (top := re.search(r"\$([\d.]+)/success", p)) and float(top.group(1)) >= 0.1}
    assert large, "the page has prices on both sides of $0.1"
    monkeypatch.setattr(get_settings(), "output_experiments", _arms("typical_p90", "per_1k"))
    shown = await _answers(clients, caller)
    cli = _cli_prices(shown["cli_search"])
    assert _units(cli.values()) == _units(r["price"] for r in shown["mcp_search"][0]["results"]) == {"per 1K"}
    assert all(re.fullmatch(r"\$\d{3,}/1K successes", cli[i]) for i in large)
    assert _units(_get_prices(shown["cli_get"])) == {"per 1K"}
    assert _units(r["price"] for r in shown["mcp_get"][0]["endpoint"]["routes"]) == {"per 1K"}


async def test_a_page_of_mostly_large_prices_keeps_every_unit(caller, clients, monkeypatch):
    read = {"query": "image generation", "endpoint_id": "google-ai.image-gen.gemini-3-pro-image"}
    monkeypatch.setattr(get_settings(), "output_experiments", _arms(units="control"))
    control = await _answers(clients, caller, **read)
    tops = [float(top) for p in _cli_prices(control["cli_search"]).values() for top in re.findall(r"([\d.]+)/success", p)]
    assert min(tops) < 0.1 <= median(tops), "the page has prices on both sides of $0.1, most of them above"
    monkeypatch.setattr(get_settings(), "output_experiments", _arms(units="per_1k"))
    shown = await _answers(clients, caller, **read)
    assert (shown["cli_search"], shown["cli_get"]) == (control["cli_search"], control["cli_get"])
    assert _without_price(shown) == _without_price(control)
    _same_text_on_both_surfaces(shown)


def test_a_routed_row_keeps_the_units_of_a_page_of_mostly_large_prices():
    def row(endpoint_id: str, usd: float, **fields) -> dict:
        return {"id": endpoint_id, "provider": endpoint_id.split(".")[0],
                "cost": {"type": "per_success", "usd": usd, "currency": "USD"}, **fields}

    def shown(*usd: float) -> dict[str, str]:
        rows = [row(ROUTED, 0.00099, kind="routed", daily_free={"left": 5, "limit": 10}),
                *(row(f"p{i}.x", u) for i, u in enumerate(usd))]
        page = catalog_views.search_prices(rows, BOTH, {ROUTED: _routed_cost(10_000, 14_000)})
        view, _ = catalog_views.search({"results": rows, "total": len(rows)}, query="x", days=None, sort="best",
                                       connected=set, shown=page)
        return {r["id"]: r["price"] for r in view["results"]}

    assert shown(0.02, 0.2, 0.3) == {
        ROUTED: f"5/10 daily free left, then {TYPICAL}", "p0.x": "$0.02/success", "p1.x": "$0.2/success", "p2.x": "$0.3/success"}
    assert shown(0.02, 0.05, 0.3) == {
        ROUTED: f"5/10 daily free left, then {P90}", "p0.x": "$20/1K successes", "p1.x": "$50/1K successes",
        "p2.x": "$300/1K successes"}


async def test_a_providers_price_follows_its_jobs_other_providers_on_both_surfaces(caller, clients, monkeypatch):
    """The CLI prints them beside it, and the MCP `price` is the CLI's text."""
    await _seed_costs(endpoint_id=PHONE)
    monkeypatch.setattr(get_settings(), "output_experiments", _arms("typical_p90", "per_1k"))
    shown = await _answers(clients, caller, endpoint_id="leadmagic.people.phone.find")
    assert shown["mcp_get"][0]["endpoint"]["price"] == "$125/1K successes"
    assert "price: $125/1K successes\n" in shown["cli_get"] and P90 in shown["cli_get"]
    assert _units(_get_prices(shown["cli_get"])) == {"per 1K"}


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


BOTH = {"routed_price": "typical_p90", "price_units": "per_1k"}


def _routed_cost(typical: int | None, p90: int | None, *, window: int = 7, first_ago: int = 9) -> dict:
    at = datetime.now(timezone.utc).replace(tzinfo=None)
    return {"cost_per_success_median_micro": typical, "cost_per_success_p90_micro": p90,
            "distribution_window_days": window if typical is not None else None,
            "distribution_window_start": stats.window_days(at, days=window) if typical is not None else None,
            "first_day": (at - timedelta(days=first_ago)).strftime("%Y-%m-%d"),
            "computed_at": at.isoformat(timespec="seconds") + "Z"}


@pytest.mark.parametrize("cost,arms,others,text", [
    (_routed_cost(4_210, 9_870), {"routed_price": "typical_p90"}, [], "~$0.00421/success (p90 $0.00987)"),
    (_routed_cost(4_210, 9_870), BOTH, [], "~$4.21/1K successes (p90 $9.87)"),
    (_routed_cost(420, 1_330), BOTH, [], "~$0.42/1K successes (p90 $1.33)"),
    (_routed_cost(4_210, 9_870), BOTH, ["$0.2/call", "$0.3/call"], "~$0.00421/success (p90 $0.00987)"),
    (_routed_cost(120_000, 1_234_000), BOTH, ["$0.002/call", "$0.003/call"], "~$120/1K successes (p90 $1230)"),
    (_routed_cost(120_000, 300_000, window=30, first_ago=31), BOTH, [], "~$0.12/success (p90 $0.3)"),
    (_routed_cost(4_210, 9_870, first_ago=6), BOTH, [], None),     # the rows start inside the window
    (_routed_cost(None, None), BOTH, [], None),                     # no spread
    (_routed_cost(4_210, 9_870), {"routed_price": "control", "price_units": "per_1k"}, [], None),
])
def test_the_routed_price_follows_the_page(cost, arms, others, text):
    page = [(ROUTED, "$0.00099/success"), *((None, price) for price in others)]
    assert prices.prices(arms, page, {ROUTED: cost}).routed_text(ROUTED) == text


@pytest.mark.parametrize("before,after", [
    ("$0.00018/success", "$0.18/1K successes"),
    ("$0.00124/call", "$1.24/1K calls"),
    ("$0.0019-$0.095/row", "$1.9-$95/1K rows"),
    ("$0.276/success", "$276/1K successes"),
    ("$0.05-$0.2/call", "$50-$200/1K calls"),
    ("$1.5/call", "$1500/1K calls"),
    ("$1.2e-07/result", "$0.00012/1K results"),
    ("$0.0019/URL", "$1.9/1K URLs"),
    ("50/50 daily free left, then $0.00095/success", "50/50 daily free left, then $0.95/1K successes"),
    ("$0.0064/technology", "$6.4/1K technologies"),
    *((same, same) for same in ("free", "variable", "free trial, 5 calls/day per team", "$0.0245/started 10 emails",
                                "$0.0001/s", "$0.05/second", "5 api units/call")),
])
def test_per_1k_text_reads_as_tested(before, after):
    small, large = [(None, "$0.002/call")], [(None, "$0.2/call")]
    assert prices.prices({"price_units": "per_1k"}, small).text(before) == after
    assert prices.prices({"price_units": "per_1k"}, large).text(before) == before
    assert prices.prices({"price_units": "control"}, small).text(before) == before


@pytest.mark.parametrize("page,per_1k", [
    (["$0.01/call", "$0.02/call", "$5/call"], True),
    (["$0.01/call", "$0.2/call", "$5/call"], False),
    (["$0.04/call", "$0.16/call"], False),                         # a median of exactly $0.1
    (["$0.001-$0.3/call"], False),                                 # a range counts by its top
    (["$0.2/call", "free", "free", "$0.0001/s", "$0.0001/second", "1 api units/call", "variable"], False),
    (["free", "variable"], False),
    ([], False),
])
def test_the_median_of_the_per_unit_prices_decides(page, per_1k):
    assert prices.prices({"price_units": "per_1k"}, [(None, price) for price in page]).per_1k is per_1k


def test_a_get_counts_the_prices_it_shows():
    """The overflow price and the routes or providers within the limit and the team's pin, not those
    the answer leaves out."""
    def cost(usd: float) -> dict:
        return {"type": "per_call", "usd": usd, "currency": "USD"}

    def per_1k(body: dict, limit: int | None = None, pin: str | None = None) -> bool:
        return catalog_views.endpoint_prices(body, {"price_units": "per_1k"}, {}, limit=limit,
                                             pinned=lambda _: pin).per_1k

    own = {"id": "a.x", "provider": "a", "capability": "x", "cost": cost(0.01)}
    siblings = [{"id": f"{p}.x", "provider": p, "cost": cost(usd)} for p, usd in (("b", 0.02), ("c", 1), ("d", 1), ("e", 1))]
    body = {"endpoint": own, "siblings": siblings, "siblings_ranked": True}
    assert not per_1k(body) and per_1k(body, limit=2) and per_1k(body, pin="b")
    assert not per_1k({"endpoint": own | {"overflow_price_usd": 0.5}})
    routed = {"endpoint": {"id": "treg.x", "kind": "routed", "provider": "treg", "cost": cost(0.01)},
              "routing": {"plan": [{"endpoint_id": "b.x", "cost": cost(0.02), "usd": 5},
                                   {"endpoint_id": "c.x", "cost": cost(0.02), "usd": 5}],
                          "also": [{"endpoint_id": f"{p}.x", "cost": cost(1)} for p in "def"]}}
    assert per_1k(routed) and not per_1k(routed, limit=5)


async def test_a_daily_free_row_names_the_same_price_on_both_surfaces(caller, clients, monkeypatch, sponsor):
    monkeypatch.setattr(get_settings(), "output_experiments", _arms(units="per_1k"))
    token = session.make_identity(caller["id"])
    cli = CLI | {"X-Treg-Catalog-Output": "text", "X-Treg-Token": token, "X-Treg-Org": caller["org"], "X-Treg-View": "1"}
    query = "fetchinio linkedin profile"
    page = (await clients.get("/catalog/search", params={"q": query}, headers=cli)).json()["text"]
    async with paired_mcp_session() as client:
        out, _ = await _tool(client, "/mcp/", token, "catalog_search", {"query": query}, modern=True)
    row = next(r for r in out["results"] if r["endpoint_id"] == FETCHIN)
    assert row["price"] == "$1.5/1K calls"
    assert row["daily_free"] == _cli_prices(page)[FETCHIN] == "99/100 daily free left (sponsored by Acme), then $1.5/1K calls"


async def test_alias_shows_the_same_price_arm(caller, clients, monkeypatch):
    await _seed_costs()
    token = session.make_identity(caller["id"])

    monkeypatch.setattr(get_settings(), "output_experiments", _arms("typical_p90", "per_1k"))
    async with paired_mcp_session() as client:
        await _tool(client, "/mcp/", token, "catalog_search", {"query": QUERY}, modern=True)
        await app.state.endpoint_observation_reader.wait_for_idle()
        for path in ("/mcp/", "/mcp/v2/"):
            search = await _tool(client, path, token, "catalog_search", {"query": QUERY}, modern=True)
            detail = await _get(client, token, ROUTED, path=path, modern=True)
            for body in search:
                assert next(row for row in body["results"] if row["endpoint_id"] == ROUTED)["price"] == P90
            for body in detail:
                assert body["endpoint"]["price"] == P90


def _trial(arm, units="control"):
    weights = {a: 100 if a == arm else 0 for a in ("control", "typical", "typical_p90")}
    return json.dumps({**json.loads(_arms(units=units)), "routed_price_v2": {"arms": weights, "salt": "trial"}})


@pytest.mark.parametrize("units,full", [("control", TYPICAL), ("per_1k", P90)])
async def test_three_price_arms_compare_the_same_page(caller, clients, monkeypatch, posthog_events, units, full):
    await _seed_costs()
    seen = {}
    for arm in ("control", "typical", "typical_p90"):
        monkeypatch.setattr(get_settings(), "output_experiments", _trial(arm, units))
        answer = seen[arm] = await _answers(clients, caller)
        _same_text_on_both_surfaces(answer)
        assert "price" in answer["mcp_get"][0]["endpoint"]
        for body in answer["mcp_get"]:
            if arm != "control":
                assert body["endpoint"]["price"] == full
        if arm != "control":
            assert f"price: {full}\n" in answer["cli_get"]
        expected = {"control": "$0.99/1K successes" if units == "per_1k" else "$0.00099/success",
                    "typical": full.split(" (")[0], "typical_p90": full}[arm]
        assert _cli_prices(answer["cli_search"])[ROUTED] == _row(answer, ROUTED)["price"] == expected
        assert _without_price(answer) == _without_price(seen["control"])
    events = [e["properties"] for e in await posthog_events("catalog_search_called")]
    for source in ("cli", "mcp"):
        for arm in seen:
            rows = [e for e in events if e["source"] == source and e.get("exp_routed_price_v2") == arm]
            assert len(rows) == 2
            last = rows[-1]
            assert last["routed_price_eligible"] == 1
            assert last["routed_price_shown"] == int(arm != "control")
            assert last["price_per_1k"] == (units == "per_1k")


async def test_unavailable_estimates_never_count_as_exposure(caller, clients, monkeypatch, posthog_events):
    await _seed_costs(reaches_back=False)
    monkeypatch.setattr(get_settings(), "output_experiments", _trial("typical"))
    page = await _answers(clients, caller)
    _same_text_on_both_surfaces(page)
    assert "~$" not in page["cli_search"]
    rows = [e["properties"] for e in await posthog_events("catalog_search_called")]
    assert {e["source"] for e in rows} == {"cli", "mcp"}
    assert all(e["routed_price_shown"] == e["routed_price_eligible"] == 0 for e in rows)


@pytest.mark.parametrize("mode", ["json", None])
async def test_no_exposure_when_cli_output_is_json_or_unknown(caller, clients, monkeypatch, posthog_events, mode):
    monkeypatch.setattr(get_settings(), "output_experiments", _trial("typical"))
    headers = CLI | {"X-Treg-View": "1", "X-Treg-Token": session.make_identity(caller["id"])}
    if mode:
        headers["X-Treg-Catalog-Output"] = mode
    result = await clients.get("/catalog/search", params={"q": QUERY}, headers=headers)
    assert result.status_code == 200
    event, = await posthog_events("catalog_search_called")
    props = event["properties"]
    assert props["exp_routed_price_v2"] == "typical"
    assert props["catalog_output"] == (mode or "unknown")
    assert "routed_price_shown" not in props and "routed_price_eligible" not in props


async def test_failed_cli_render_keeps_assignment_without_exposure(caller, clients, monkeypatch, posthog_events):
    monkeypatch.setattr(get_settings(), "output_experiments", _trial("typical"))

    def fail(*args, **kwargs):
        raise ValueError("broken view")

    monkeypatch.setattr(catalog_views, "search", fail)
    headers = CLI | {"X-Treg-View": "1", "X-Treg-Token": session.make_identity(caller["id"]),
                     "X-Treg-Catalog-Output": "text"}
    result = await clients.get("/catalog/search", params={"q": QUERY}, headers=headers)
    assert result.status_code == 200 and "results" in result.json()
    event, = await posthog_events("catalog_search_called")
    props = event["properties"]
    assert props["exp_routed_price_v2"] == "typical"
    assert "routed_price_shown" not in props and "routed_price_eligible" not in props


def test_only_one_active_routed_price_factor(monkeypatch):
    both = {**json.loads(_arms("control")), **json.loads(_trial("typical"))}
    monkeypatch.setattr(get_settings(), "output_experiments", json.dumps(both))
    assert not ox.running()
    both["routed_price"]["enabled"] = False
    monkeypatch.setattr(get_settings(), "output_experiments", json.dumps(both))
    assert ox.arms("test") == {"routed_price_v2": "typical", "price_units": "control"}
