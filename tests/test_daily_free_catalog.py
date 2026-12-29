"""Sponsored endpoints in the catalog: `daily_free` on search rows and on `catalog get`, the
`free` filter, and the same on the team MCP. The balance (`registry.sponsor_balance`) is asked at
most once per answer, only when it lists a sponsored endpoint and only for a known team; whatever
it answers, the catalog still answers, with numbers or without."""
from __future__ import annotations

import asyncio
import json
import time
from datetime import UTC, datetime

import pytest
from httpx import AsyncClient
from sqlalchemy.exc import OperationalError

from test_mcp_directory import _call_tool, _rpc, paired_mcp_session

from treg import mcp, policy
from treg.application import daily_free
from treg.application.call import sponsored as sponsored_call
from treg.config import get_settings
from treg.domain.catalog import sponsored as sponsored_scope
from treg.domain.catalog import store
from treg.routers.views import catalog as catalog_views

VIEW = {"X-Treg-View": "1"}
ANONYMOUS = {"X-Treg-Token": ""}
SERP = "serpapi.google.serp.organic"            # $0.015 per success
FETCHIN = "fetchinio.linkedin.user.profile"     # $0.0015 per call
TEMPLATED = "akta.website-traffic"            # the team MCP attaches a call_template to its rows
SEARCH = "serpapi google organic"               # SERP leads: the query names its provider
QUERY = "google search results"                 # SERP sits under its routed job here
JOB = "treg.google.serp.organic"                  # that routed job
LINKEDIN_JOB = "treg.linkedin.user.profile"       # FETCHIN's routed job
JOBS = {JOB, LINKEDIN_JOB}                        # routed, so offered through the sponsored providers under them
RESET = datetime(2030, 1, 1, 15, tzinfo=UTC)
INIT = {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "test", "version": "1"}}


def _deep() -> str:
    """An endpoint a sponsored call can reach that `QUERY` ranks past the 30 rows of a page, however
    the page groups them."""
    cat = store.load()
    rows, _ = store.search(QUERY, cat, 200)
    return next(ep["id"] for ep, _ in rows[100:]
                if sponsored_scope.in_scope(ep) and sponsored_call.unservable(ep) is None
                and ep["provider"] not in cat.trial_pools
                and ep["provider"] == "serpapi")  # `SEARCH` names serpapi, so it finds DEEP too


DEEP = _deep()


@pytest.fixture
def sponsor(monkeypatch):
    """Two pools: the deployment's own (SERP, DEEP) and one sponsored by Acme (FETCHIN, TEMPLATED). `balance`
    answers `state["mode"]` and records each context it is asked with."""
    state: dict = {"mode": "answer", "asked": []}

    async def balance(ctx):
        state["asked"].append(ctx)
        mode = state["mode"]
        if mode == "raise":
            raise RuntimeError("kv down")
        if mode == "slow":
            await asyncio.sleep(5)
        if mode == "invalid":
            return {"house": policy.PoolBalance(left=400, limit=300)}
        if mode == "partial":
            return {"house": policy.PoolBalance(left=221, limit=300)}
        if mode == "used_up":
            return {"house": policy.PoolBalance(left=0, limit=300), "acme": policy.PoolBalance(left=0, limit=100)}
        if mode == "paused":
            return {"house": policy.PoolBalance(221, 300, unavailable_until=RESET),
                    "acme": policy.PoolBalance(99, 100, unavailable_until=RESET)}
        return {"house": policy.PoolBalance(left=221, limit=300), "acme": policy.PoolBalance(left=99, limit=100)}

    async def total(ctx):
        mode = state["mode"]
        if mode == "raise":
            raise RuntimeError("kv down")
        if mode == "partial":
            return None
        return policy.PoolBalance(0 if mode == "used_up" else 312, 400,
                                  unavailable_until=RESET if mode == "paused" else None)

    async def admission(ctx):
        return policy.SponsorGrant()

    async def finish(ctx, grant, outcome):
        return None

    registry = policy.PolicyRegistry()
    registry.on_sponsor(pools=[policy.SponsorPool(id="house", endpoints=[SERP, DEEP]),
                               policy.SponsorPool(id="acme", endpoints=[FETCHIN, TEMPLATED], label="Acme")],
                        admission=admission, finish=finish, balance=balance, total=total)
    monkeypatch.setattr(policy, "registry", registry)
    monkeypatch.setenv("TREG_SPONSORED_FORWARD_URL", "http://sponsored.internal")
    monkeypatch.setenv("TREG_SPONSORED_FORWARD_TOKEN", "forward-secret")
    get_settings.cache_clear()
    yield state
    get_settings.cache_clear()


async def _search(c: AsyncClient, *, headers: dict | None = None, **params) -> dict:
    r = await c.get("/catalog/search", params={"q": SEARCH, **params}, headers=headers or {})
    assert r.status_code == 200, r.text
    return r.json()


def _rows(body: dict) -> dict[str, dict]:
    return {row["id"]: row for row in body["results"]}


async def _signed_in_ids(c: AsyncClient) -> tuple[int, str]:
    me = (await c.get("/auth/me")).json()
    return (await c.get("/orgs")).json()[0]["org_id"], me["email"]


# ---- the team's total ----------------------------------------------------------------------------

@pytest.mark.parametrize("mode, answer", [
    ("answer", {"left": 312, "limit": 400}),
    ("used_up", {"left": 0, "limit": 400}),
    ("paused", {"left": 312, "limit": 400, "unavailable_until": "2030-01-01T15:00:00Z"}),
    ("partial", {"left": None, "limit": None}),
    ("raise", {"left": None, "limit": None}),
])
async def test_the_team_reads_its_calls_left_over_every_pool(clients, sponsor, mode, answer):
    sponsor["mode"] = mode
    r = await clients.get("/catalog/daily-free")
    assert (r.status_code, r.json()) == (200, answer)
    assert r.headers["cache-control"] == "private, no-store"


@pytest.mark.parametrize("headers", [ANONYMOUS, {"X-Treg-End-User": "eu-1"}])
async def test_a_reader_who_can_make_no_sponsored_call_reads_no_total(clients, sponsor, headers):
    assert (await clients.get("/catalog/daily-free", headers=headers)).json() == {"left": None, "limit": None}


async def test_a_deployment_without_a_sponsor_has_no_total(clients):
    assert (await clients.get("/catalog/daily-free")).json() == {"left": None, "limit": None}


# ---- search --------------------------------------------------------------------------------------

@pytest.mark.parametrize("engine", ["", "agent"])
async def test_a_sponsored_row_carries_its_pool_and_todays_numbers(clients, sponsor, engine):
    body = await _search(clients, engine=engine, limit=25)
    serp = _rows(body)[SERP]
    assert serp["daily_free"] == {"left": 221, "limit": 300, "sponsored_by": None}
    assert all("daily_free" not in row for row in body["results"] if row["id"] not in (SERP, DEEP, FETCHIN, TEMPLATED))
    org_id, email = await _signed_in_ids(clients)
    [ctx] = sponsor["asked"]
    assert (ctx.org_id, ctx.caller_email, ctx.owner_email, ctx.org_has_paid) == (org_id, email, email, False)
    assert ctx.org_created_at is not None and ctx.user_id is not None


async def test_the_balance_is_asked_once_however_many_rows_are_sponsored(clients, sponsor):
    body = await _search(clients, free=1, q="")
    assert set(_rows(body)) == {SERP, DEEP, FETCHIN, TEMPLATED} | JOBS
    assert len(sponsor["asked"]) == 1
    rows = _rows(body)
    assert rows[FETCHIN]["daily_free"] == {"left": 99, "limit": 100, "sponsored_by": "Acme"}
    assert rows[DEEP]["daily_free"] == rows[SERP]["daily_free"]


async def test_no_balance_without_a_sponsored_row_or_without_a_team(clients, sponsor):
    body = await _search(clients, q="tiktok comments")
    assert body["results"] and all("daily_free" not in row for row in body["results"])
    anonymous = await _search(clients, headers=ANONYMOUS)
    assert anonymous["results"]
    assert sponsor["asked"] == []
    assert _rows(anonymous)[SERP]["daily_free"] == {"left": None, "limit": None, "sponsored_by": None}


async def test_a_known_caller_is_remembered_for_the_next_search(clients, sponsor, monkeypatch):
    await _search(clients)
    from treg.domain.identity import access

    async def no_read(*args, **kwargs):
        raise AssertionError("the caller was read again")
    monkeypatch.setattr(access, "require_member", no_read)
    from treg.routers import sponsored
    monkeypatch.setattr(sponsored, "require_member", no_read)
    body = await _search(clients)
    assert _rows(body)[SERP]["daily_free"]["left"] == 221 and len(sponsor["asked"]) == 2


@pytest.mark.parametrize("error", [ConnectionRefusedError(61, "Connection refused"),
                                   OperationalError("SELECT 1", {}, Exception("pool exhausted"))])
async def test_a_caller_read_that_fails_shows_no_numbers_and_search_and_get_still_answer(
        clients, sponsor, monkeypatch, caplog, error):
    from treg.routers import sponsored

    async def database_down(*args, **kwargs):
        raise error
    monkeypatch.setattr(sponsored, "require_member", database_down)
    with caplog.at_level("WARNING", logger="treg"):
        body = await _search(clients)
        got = await clients.get(f"/catalog/endpoints/{SERP}")
    assert _rows(body)[SERP]["daily_free"] == {"left": None, "limit": None, "sponsored_by": None}
    assert got.status_code == 200, got.text
    assert got.json()["endpoint"]["daily_free"]["left"] is None
    lines = [r.getMessage() for r in caplog.records if "sponsored_caller_unread" in r.getMessage()]
    assert lines == [f"event=sponsored_caller_unread error={type(error).__name__}"] * 2
    assert sponsor["asked"] == []


@pytest.mark.parametrize("mode", ["partial", "raise", "slow", "invalid"])
async def test_a_balance_that_fails_shows_no_numbers_and_the_search_still_answers(clients, sponsor, mode):
    sponsor["mode"] = mode
    started = time.monotonic()
    body = await _search(clients, free=1, q="")
    assert time.monotonic() - started < 2
    rows = _rows(body)
    assert rows[FETCHIN]["daily_free"] == {"left": None, "limit": None, "sponsored_by": "Acme"}
    house = {"left": 221, "limit": 300} if mode == "partial" else {"left": None, "limit": None}
    assert rows[SERP]["daily_free"] == house | {"sponsored_by": None}


async def test_the_view_prints_each_form_and_the_note_only_beside_a_sponsored_row(clients, sponsor):
    viewed = (await clients.get("/catalog/search", params={"free": 1, "limit": 25}, headers=VIEW)).json()["text"]
    assert '"221/300 daily free left, then $0.015/success"' in viewed
    assert '"99/100 daily free left (sponsored by Acme), then $0.0015/call"' in viewed
    assert f"daily_free: {json.dumps(catalog_views.DAILY_FREE_NOTE)}" in viewed
    sponsor["mode"] = "raise"
    bare = (await clients.get("/catalog/search", params={"free": 1}, headers=VIEW)).json()["text"]
    assert '"daily free, then $0.015/success"' in bare
    assert '"daily free (sponsored by Acme), then $0.0015/call"' in bare
    other = (await clients.get("/catalog/search", params={"q": "tiktok comments"}, headers=VIEW)).json()["text"]
    assert "daily free" not in other and "daily_free" not in other


async def test_numbers_are_never_kept_by_a_shared_cache(clients, sponsor):
    r = await clients.get("/catalog/search", params={"q": SEARCH})
    assert r.headers["cache-control"] == "private, no-store"
    anonymous = await clients.get("/catalog/search", params={"q": SEARCH}, headers=ANONYMOUS)
    assert "cache-control" not in anonymous.headers


@pytest.mark.parametrize("engine", ["", "agent"])
async def test_the_ranking_is_the_same_with_a_sponsor(clients, sponsor, monkeypatch, engine):
    sponsored = [row["id"] for row in (await _search(clients, engine=engine, limit=50))["results"]]
    monkeypatch.setattr(policy, "registry", policy.PolicyRegistry())
    plain = await _search(clients, engine=engine, limit=50)
    assert [row["id"] for row in plain["results"]] == sponsored


async def test_without_a_sponsor_nothing_changes(clients, monkeypatch):
    monkeypatch.setattr(policy, "registry", policy.PolicyRegistry())
    called = []
    from treg.routers import sponsored
    monkeypatch.setattr(sponsored, "remembered", lambda who_reads, callers: called.append(1))
    r = await clients.get("/catalog/search", params={"q": SEARCH}, headers=VIEW)
    assert "daily_free" not in r.text and "daily free" not in r.text and "cache-control" not in r.headers
    get = await clients.get(f"/catalog/endpoints/{SERP}", headers=VIEW)
    assert "daily_free" not in get.text and ":free" not in get.text
    assert called == []


# ---- the filter ----------------------------------------------------------------------------------

async def test_the_filter_lists_every_sponsored_endpoint_with_no_words(clients, sponsor):
    body = await _search(clients, free=1, q="")
    assert body["daily_free_only"] is True and body["total"] == 6
    assert set(_rows(body)) == {SERP, DEEP, FETCHIN, TEMPLATED} | JOBS


async def test_the_filter_runs_before_the_cut(clients, sponsor):
    unfiltered = await _search(clients, q=QUERY, limit=30)
    assert DEEP not in _rows(unfiltered)
    body = await _search(clients, q=QUERY, free=1, limit=3)
    assert set(_rows(body)) == {JOB, SERP, DEEP}


async def test_the_filter_with_added_keeps_only_new_sponsored_tools(clients, sponsor):
    body = await _search(clients, q="", free=1, added_within_days=365)
    added = {ep["id"] for ep in store.load().endpoints if store.added_keep(store.added_options(365, ""))(ep)}
    assert set(_rows(body)) == ({SERP, DEEP, FETCHIN, TEMPLATED} | JOBS) & added
    assert body["daily_free_only"] is True


async def test_the_filter_on_a_deployment_without_a_sponsor_says_so(clients):
    viewed = (await clients.get("/catalog/search", params={"free": 1}, headers=VIEW)).json()
    assert viewed["data"]["results"] == []
    assert "this registry offers no tool with daily free" in viewed["text"]


# ---- catalog get ---------------------------------------------------------------------------------

@pytest.mark.parametrize("engine", ["", "agent"])
async def test_a_routed_row_over_a_sponsored_provider_is_marked_with_its_pool(clients, sponsor, engine):
    r = await clients.get("/catalog/search", params={"q": QUERY, "engine": engine}, headers=VIEW)
    data, text = r.json()["data"], r.json()["text"]
    assert _rows(data)[JOB]["daily_free"] == {"left": 221, "limit": 300, "sponsored_by": None}
    assert "daily_free_routed" not in data
    assert f"daily_free: {json.dumps(catalog_views.DAILY_FREE_NOTE)}" in text
    assert len(sponsor["asked"]) == 1


async def test_without_a_sponsor_a_routed_row_is_not_marked(clients, monkeypatch):
    monkeypatch.setattr(policy, "registry", policy.PolicyRegistry())
    r = await clients.get("/catalog/search", params={"q": QUERY, "engine": "agent"}, headers=VIEW)
    assert "daily_free" not in r.text


async def test_get_of_a_routed_row_calls_it_with_free(clients, sponsor):
    data = (await clients.get(f"/catalog/endpoints/{JOB}", headers=VIEW)).json()["data"]
    offer = data["endpoint"]["daily_free"]
    assert (offer["left"], offer["limit"]) == (221, 300)
    assert offer["call_template"].startswith(f"treg call {JOB}:free ")
    asked = (await clients.get(f"/catalog/endpoints/{JOB}:free")).json()
    assert asked["call_template"].startswith(f"treg call {JOB}:free ")


def test_a_row_over_two_pools_counts_both_and_names_no_one_sponsor():
    house, acme = policy.SponsorPool(id="house", endpoints=[SERP]), policy.SponsorPool(id="acme", endpoints=[FETCHIN],
                                                                                     label="Acme")
    balances = {"house": policy.PoolBalance(left=3, limit=5), "acme": policy.PoolBalance(left=1, limit=2)}
    assert daily_free.terms([house, acme], balances) == {"left": 4, "limit": 7, "sponsored_by": None}
    assert daily_free.terms([acme], balances) == {"left": 1, "limit": 2, "sponsored_by": "Acme"}
    assert daily_free.terms([house, acme], {"house": balances["house"]})["left"] is None


def test_only_pools_with_calls_left_count_toward_a_pause():
    one, two = (policy.SponsorPool(id=i, label="Acme", call_max_micro=10_000) for i in ("one", "two"))
    first = policy.PoolBalance(3, 4, unavailable_until=RESET)
    second = policy.PoolBalance(1, 2, unavailable_until=datetime.fromisoformat("2030-01-01T16:00:00+02:00"))
    empty = policy.PoolBalance(0, 2, unavailable_until=RESET)
    assert daily_free.terms([one], {"one": first}) == {
        "left": 3, "limit": 4, "sponsored_by": "Acme", "call_max_usd": 0.01, "unavailable_until": "2030-01-01T15:00:00Z"}
    both = daily_free.terms([one, two], {"one": first, "two": second})
    assert both == {"left": 4, "limit": 6, "sponsored_by": "Acme", "call_max_usd": 0.01,
                    "unavailable_until": "2030-01-01T14:00:00Z"}
    assert not daily_free.used_up(both) and not daily_free.available_now(both)
    assert daily_free.terms([one, two], {"one": empty, "two": second})["unavailable_until"] == both["unavailable_until"]
    for balances in ({"one": first, "two": policy.PoolBalance(1, 2)}, {"one": first}):
        offer = daily_free.terms([one, two], balances)
        assert "unavailable_until" not in offer and daily_free.available_now(offer)
    exhausted = daily_free.terms([one], {"one": empty})
    assert daily_free.used_up(exhausted) and "unavailable_until" not in exhausted


@pytest.mark.parametrize("pool_hour, route_hour", [(14, 15), (15, 14), (15, None), (None, 15)])
def test_a_route_waits_for_both_the_pool_and_its_narrower_balance(pool_hour, route_hour):
    route = policy.PoolBalance(2, 3, unavailable_until=RESET.replace(hour=route_hour) if route_hour else None)
    balance = policy.PoolBalance(4, 5, {JOB: route}, RESET.replace(hour=pool_hour) if pool_hour else None)
    offer = daily_free.terms([policy.SponsorPool("house")], {"house": balance}, JOB)
    assert offer == {"left": 2, "limit": 3, "sponsored_by": None, "unavailable_until": "2030-01-01T15:00:00Z"}


async def test_get_says_the_numbers_and_calls_with_free(clients, sponsor):
    r = await clients.get(f"/catalog/endpoints/{SERP}", headers=VIEW)
    data, text = r.json()["data"], r.json()["text"]
    offer = data["endpoint"]["daily_free"]
    assert {k: offer[k] for k in ("left", "limit", "sponsored_by")} == {"left": 221, "limit": 300, "sponsored_by": None}
    assert offer["call_template"].startswith(f"treg call {SERP}:free ")
    assert data["call_template"].startswith(f"treg call {SERP} "), "the paid line is unchanged"
    assert 'daily_free: "221/300 daily free left, then $0.015/success: once used up, call it without :free"' in text
    assert f"call: treg call {SERP}:free " in text
    assert r.headers["cache-control"] == "private, no-store"
    assert len(sponsor["asked"]) == 1


def test_the_per_call_cap_is_said_by_get_and_left_off_the_search_row():
    offer = {"left": 29, "limit": 30, "sponsored_by": None, "call_max_usd": 0.01}
    assert catalog_views.daily_free(offer, "variable") == "29/30 daily free left, then variable"
    assert catalog_views.daily_free_terms(offer, "variable") == (
        "29/30 daily free left, then variable: once used up, call it without :free. "
        "A request that would cost more than $0.01 stops there and offers the paid call")


async def test_get_of_a_sponsors_endpoint_names_the_sponsor_and_survives_a_failing_balance(clients, sponsor):
    sponsor["mode"] = "slow"
    text = (await clients.get(f"/catalog/endpoints/{FETCHIN}", headers=VIEW)).json()["text"]
    assert ('daily_free: "a few calls a day at no cost (sponsored by Acme), then $0.0015/call: '
            'once used up, call it without :free"') in text


async def test_get_of_an_async_sponsored_endpoint_still_awaits_on_the_free_line(clients, sponsor):
    body = (await clients.get(f"/catalog/endpoints/{SERP}")).json()
    body["endpoint"]["async"] = True
    view, _ = catalog_views.endpoint(body, access=None, pinned=lambda _: None, limit=None, base_url="")
    assert view["call"].startswith(f"treg call {SERP}:free ") and view["call"].endswith(" --await --timeout 900")


async def test_get_of_a_used_up_endpoint_calls_it_paid_and_promises_no_time(clients, sponsor):
    """An exhausted balance carries no temporary reset."""
    sponsor["mode"] = "used_up"
    r = await clients.get(f"/catalog/endpoints/{FETCHIN}", headers=VIEW)
    data, text = r.json()["data"], r.json()["text"]
    assert data["endpoint"]["daily_free"] == {"left": 0, "limit": 100, "sponsored_by": "Acme"}, "no :free line"
    assert ('daily_free: "0/100 daily free left (sponsored by Acme), none available right now: try :free again '
            'later, or call it without :free at $0.0015/call"') in text
    assert "today" not in text and "tomorrow" not in text
    assert f"call: treg call {FETCHIN} " in text and f"{FETCHIN}:free " not in text
    assert "not charged" not in text, "the paid call line is charged"
    search = await _search(clients, q="fetchin linkedin user profile", engine="agent")
    assert _rows(search)[FETCHIN]["daily_free"]["left"] == 0, "search rows keep 0/N"


async def test_access_says_a_free_call_is_not_charged(clients, sponsor):
    text = (await clients.get(f"/catalog/endpoints/{SERP}", headers=VIEW)).json()["text"]
    [access] = [line for line in text.splitlines() if line.startswith("access:")]
    assert access.endswith('; calls with :free are not charged"')
    other = (await clients.get("/catalog/endpoints/serpapi.youtube.search.videos", headers=VIEW)).json()["text"]
    assert "not charged" not in other


async def test_get_of_an_endpoint_that_is_not_sponsored_is_unchanged(clients, sponsor):
    r = await clients.get("/catalog/endpoints/serpapi.youtube.search.videos", headers=VIEW)
    assert "daily_free" not in r.text and ":free" not in r.text and sponsor["asked"] == []


# ---- the team's capability pins ------------------------------------------------------------------

async def _pin_serp_away(c: AsyncClient) -> None:
    """Pin SERP's job to another provider, before this team's caller is first read and kept."""
    org_id, _ = await _signed_in_ids(c)
    r = await c.post(f"/orgs/{org_id}/pins", json={"capability": "google.serp.organic", "provider": "cloro"})
    assert r.status_code == 200, r.text


async def test_search_and_get_offer_nothing_the_teams_pin_refuses(clients, sponsor):
    await _pin_serp_away(clients)
    body = await _search(clients, limit=25)
    assert SERP in _rows(body) and "daily_free" not in _rows(body)[SERP]
    r = await clients.get(f"/catalog/endpoints/{SERP}", headers=VIEW)
    data, text = r.json()["data"], r.json()["text"]
    assert "daily_free" not in data["endpoint"] and f"{SERP}:free" not in text
    assert f"call: treg call {SERP} " in text
    fetchin = (await clients.get(f"/catalog/endpoints/{FETCHIN}")).json()["endpoint"]
    assert fetchin["daily_free"]["left"] == 99, "a row no pin refuses is still offered"


@pytest.mark.parametrize("mode", ["answer", "paused"])
async def test_the_free_filter_leaves_out_what_the_teams_pin_refuses(clients, sponsor, mode):
    sponsor["mode"] = mode
    await _pin_serp_away(clients)
    body = await _search(clients, free=1, q="")
    assert set(_rows(body)) == {DEEP, FETCHIN, TEMPLATED, LINKEDIN_JOB}
    assert body["count"] == 4 and body["total"] == 4


def _forget_kept_callers() -> None:
    from treg.api import app
    app.state._state.pop("sponsored_callers", None)


def _pinned_away_by_serp_pin() -> set[str]:
    cat = store.load()
    return {ep["id"] for ep in cat.endpoints
            if ep.get("capability") == "google.serp.organic" and ep["provider"] != "cloro"}


@pytest.mark.parametrize("params", [{"q": SEARCH}, {"q": ""}, {"q": "", "sort": "newest"}])
async def test_the_free_filter_drops_pinned_rows_before_the_page_is_cut(clients, sponsor, params):
    """The row the pin refuses goes before the ranking, the count and the cut: `limit=1` still
    shows the best row the team may try, and `total` counts only those."""
    every = [row["id"] for row in (await _search(clients, free=1, limit=100, **params))["results"]]
    assert every[0] == SERP or params["q"] == "", "the query leads with the row the pin will refuse"
    _forget_kept_callers()
    await _pin_serp_away(clients)
    expected = [i for i in every if i not in _pinned_away_by_serp_pin()]
    assert expected and expected != every
    body = await _search(clients, free=1, limit=1, **params)
    assert [row["id"] for row in body["results"]] == expected[:1]
    assert body["count"] == 1 and body["total"] == len(expected)
    assert SERP not in json.dumps(body["hints"])


@pytest.mark.parametrize("query", [SEARCH, ""])
async def test_mcp_free_search_drops_pinned_rows_before_the_page_is_cut(clients, sponsor, query):
    token = clients.headers["X-Treg-Token"]
    async with paired_mcp_session() as client:
        every = await _call_tool(client, "catalog_search", {"query": query, "free": True, "limit": 25}, token,
                                 path="/mcp/")
    every = [row["endpoint_id"] for row in every["results"]]
    assert every[0] == SERP or query == ""
    _forget_kept_callers()
    await _pin_serp_away(clients)
    expected = [i for i in every if i not in _pinned_away_by_serp_pin()]
    assert expected and expected != every
    async with paired_mcp_session() as client:
        out = await _call_tool(client, "catalog_search", {"query": query, "free": True, "limit": 1}, token,
                               path="/mcp/")
    assert [row["endpoint_id"] for row in out["results"]] == expected[:1]
    assert out["count"] == 1 and out["total_matches"] == len(expected)
    assert out["hint"] == (f"{len(expected)} tool{'' if len(expected) == 1 else 's'} marked daily free"
                           + (f" match{'es' if len(expected) == 1 else ''} {query!r}" if query else ""))
    assert out["results"][0]["daily_free"]


async def test_a_routed_row_is_not_pointed_to_a_provider_the_teams_pin_refuses(clients, sponsor):
    await _pin_serp_away(clients)
    body = await _search(clients, q=QUERY, engine="agent")
    assert JOB in _rows(body) and "daily_free" not in _rows(body)[JOB]


async def test_the_pins_come_with_the_kept_caller(clients, sponsor, monkeypatch):
    await _search(clients)
    await _pin_serp_away(clients)
    from treg.application.call import resolve

    async def no_read(*args, **kwargs):
        raise AssertionError("the pins were read again")
    monkeypatch.setattr(resolve, "capability_pins", no_read)
    assert "daily_free" in _rows(await _search(clients))[SERP], "the kept caller has no pin yet"


async def test_the_free_filter_takes_the_pins_from_the_kept_caller(clients, sponsor, monkeypatch):
    """No read per search: HTTP and the team MCP both filter on the pins kept with the caller, so a
    pin made since is not seen until the caller is read again."""
    token = clients.headers["X-Treg-Token"]

    async def mcp_free() -> list[str]:
        async with paired_mcp_session() as client:
            out = await _call_tool(client, "catalog_search", {"query": SEARCH, "free": True, "limit": 1}, token,
                                   path="/mcp/")
        return [row["endpoint_id"] for row in out["results"]]
    assert [row["id"] for row in (await _search(clients, free=1, limit=1))["results"]] == [SERP]
    assert await mcp_free() == [SERP]
    await _pin_serp_away(clients)
    from treg.application.call import sponsored as sponsored_call
    reads = []
    pins = sponsored_call.capability_pins

    async def counted(*args, **kwargs):
        reads.append(args)
        return await pins(*args, **kwargs)
    monkeypatch.setattr(sponsored_call, "capability_pins", counted)
    assert [row["id"] for row in (await _search(clients, free=1, limit=1))["results"]] == [SERP]
    assert await mcp_free() == [SERP]
    assert reads == []


async def test_mcp_offers_nothing_the_teams_pin_refuses(clients, sponsor):
    await _pin_serp_away(clients)
    token = clients.headers["X-Treg-Token"]
    async with paired_mcp_session() as client:
        search = await _call_tool(client, "catalog_search", {"query": SEARCH}, token, path="/mcp/")
        free = await _call_tool(client, "catalog_search", {"query": "", "free": True, "limit": 8}, token, path="/mcp/")
        routed = await _call_tool(client, "catalog_search", {"query": QUERY}, token, path="/mcp/")
        get = await _call_tool(client, "catalog_get", {"endpoint_id": SERP}, token, path="/mcp/")
    rows = {row["endpoint_id"]: row for row in search["results"]}
    assert SERP in rows and "daily_free" not in rows[SERP]
    assert {row["endpoint_id"] for row in free["results"]} == {DEEP, FETCHIN, TEMPLATED, LINKEDIN_JOB}
    assert free["count"] == 4 and free["total_matches"] == 4
    assert "daily_free" not in {row["endpoint_id"]: row for row in routed["results"]}[JOB]
    assert "daily_free" not in get and "daily_free" not in get["endpoint"]
    assert json.loads(get["call_template"])["endpoint_id"] == SERP


# ---- the team MCP --------------------------------------------------------------------------------

async def test_mcp_search_marks_rows_and_calls_them_with_free(clients, sponsor, posthog_events):
    token = clients.headers["X-Treg-Token"]
    async with paired_mcp_session() as client:
        out = await _call_tool(client, "catalog_search", {"query": "", "free": True, "limit": 8}, token, path="/mcp/")
        plain = await _call_tool(client, "catalog_search", {"query": "tiktok comments"}, token, path="/mcp/")
    rows = {row["endpoint_id"]: row for row in out["results"]}
    assert set(rows) == {SERP, DEEP, FETCHIN, TEMPLATED} | JOBS and out["daily_free_only"] is True
    assert rows[SERP]["daily_free"] == "221/300 daily free left, then $0.015/success"
    assert rows[FETCHIN]["daily_free"] == "99/100 daily free left (sponsored by Acme), then $0.0015/call"
    assert json.loads(rows[TEMPLATED]["call_template"])["endpoint_id"] == f"{TEMPLATED}:free"
    assert "call_template" not in rows[SERP], "a row with no template still gets none"
    assert out["daily_free_note"] == mcp._DAILY_FREE_NOTE
    assert "daily_free_note" not in plain and all("daily_free" not in row for row in plain["results"])
    assert len(sponsor["asked"]) == 1
    first, second = await posthog_events("catalog_search_called")
    props = first["properties"]
    assert props["free_only"] and not props["daily_free_unsupported"]
    assert props["daily_free_shown"] == len(rows) and props["daily_free_used_up_shown"] == 0
    assert props["daily_free_template_shown"] == sum("call_template" in row for row in rows.values()) > 0
    assert not second["properties"]["free_only"] and second["properties"]["daily_free_shown"] == 0


async def test_mcp_daily_free_miss_keeps_the_filter_and_explains_how_to_retry(clients, sponsor):
    token = clients.headers["X-Treg-Token"]
    async with paired_mcp_session() as client:
        out = await _call_tool(client, "catalog_search", {"query": "tiktok", "free": True}, token, path="/mcp/")
    assert out["daily_free_only"] is True and out["results"] == []
    assert out["count"] == out["total_matches"] == 0 and "next" not in out
    assert out["hint"] == ("no tool marked daily free matches 'tiktok'. "
                           'Call catalog_search(query="", free=true) '
                           "to list all daily-free tools, or omit free to search paid and team-key tools.")


@pytest.mark.parametrize("mode, free", [("answer", True), ("paused", False), ("paused", True)])
async def test_mcp_daily_free_search_preserves_an_own_key(clients, sponsor, posthog_events, mode, free):
    from test_mcp_search_byok import _add_connected_tool
    from treg import oauth_providers

    sponsor["mode"] = mode
    org_id, _ = await _signed_in_ids(clients)
    provider = oauth_providers.REGISTRY[store.load().by_id[TEMPLATED]["provider"]]
    await _add_connected_tool(org_id, name="connected", base_url=provider.base_url, secret_kind="env")
    async with paired_mcp_session() as client:
        page = await _call_tool(client, "catalog_search", {"query": "akta website traffic", "free": free},
                                clients.headers["X-Treg-Token"], path="/mcp/")
    row = next(r for r in page["results"] if r["endpoint_id"] == TEMPLATED)
    assert row["own_key"] and row["daily_free"]
    if mode == "answer":
        assert "own_key" in page["daily_free_note"]
    if mode == "paused" and free:
        assert "call_template" not in row
    else:
        assert json.loads(row["call_template"])["endpoint_id"] == TEMPLATED
    [event] = await posthog_events("catalog_search_called")
    assert event["properties"]["daily_free_template_shown"] == sum(
        "call_template" in r and json.loads(r["call_template"])["endpoint_id"].endswith(":free") for r in page["results"])


async def test_mcp_get_reports_daily_free_on_both_paths(clients, sponsor):
    token = clients.headers["X-Treg-Token"]
    async with paired_mcp_session() as client:
        team = await _call_tool(client, "catalog_get", {"endpoint_id": FETCHIN}, token, path="/mcp/")
        v2 = await _call_tool(client, "catalog_get", {"endpoint_id": FETCHIN}, token, path="/mcp/v2/")
    assert len(sponsor["asked"]) == 2
    assert team["daily_free"] == ("99/100 daily free left (sponsored by Acme), then $0.0015/call: "
                                  "once used up, call it without :free")
    assert team["endpoint"]["daily_free"] == {"left": 99, "limit": 100, "sponsored_by": "Acme"}
    assert json.loads(team["call_template"])["endpoint_id"] == f"{FETCHIN}:free"
    assert any(f'"{FETCHIN}:free"' in hint for hint in team["hints"])
    assert v2["daily_free"] == team["daily_free"]
    assert v2["call_template"] == team["call_template"]


@pytest.mark.parametrize("mode, left", [("answer", 99), ("used_up", 0), ("partial", None)])
async def test_catalog_get_accepts_the_free_id(clients, sponsor, posthog_events, mode, left):
    sponsor["mode"] = mode
    asked = f"{FETCHIN}:free"
    expected = FETCHIN if left == 0 else asked
    r = await clients.get(f"/catalog/endpoints/{FETCHIN}%3Afree")
    assert r.status_code == 200 and r.json()["endpoint"]["id"] == FETCHIN
    assert r.json()["call_template"].startswith(f"treg call {expected} ")
    async with paired_mcp_session() as client:
        out = await _call_tool(client, "catalog_get", {"endpoint_id": asked},
                               clients.headers["X-Treg-Token"], path="/mcp/")
    assert out["endpoint"]["id"] == FETCHIN
    assert json.loads(out["call_template"])["endpoint_id"] == expected
    [event] = await posthog_events("catalog_get_called")
    props = event["properties"]
    assert props["variant"] == "free" and props["endpoint_id"] == FETCHIN
    assert props["daily_free_offered"] and props["daily_free_left"] == left
    assert props["daily_free_used_up"] is (None if left is None else left == 0)
    assert props["call_template_variant"] == (None if left == 0 else "free")
    assert len(sponsor["asked"]) == 2


@pytest.mark.parametrize("asked", [f"{FETCHIN}:free", FETCHIN])
@pytest.mark.parametrize("mode, variant", [("answer", "free"), ("used_up", None)])
async def test_cli_get_records_the_template_it_prints(clients, sponsor, posthog_events, asked, mode, variant):
    sponsor["mode"] = mode
    cli = {"X-Treg-Client-Version": "0.0.0-test"}
    text = (await clients.get(f"/catalog/endpoints/{asked}", headers=cli | VIEW)).json()["text"]
    assert f"call: treg call {FETCHIN}{':free' if variant else ''} " in text
    async with paired_mcp_session() as client:
        await _call_tool(client, "catalog_get", {"endpoint_id": asked}, clients.headers["X-Treg-Token"], path="/mcp/")
    events = await posthog_events("catalog_get_called")
    assert sorted(e["properties"]["source"] for e in events) == ["cli", "mcp"]
    assert [e["properties"]["call_template_variant"] for e in events] == [variant, variant]


async def test_catalog_get_explains_an_unoffered_variant(clients, sponsor, posthog_events):
    endpoint_id = "serpapi.youtube.search.videos"
    asked = f"{endpoint_id}:free"
    r = await clients.get(f"/catalog/endpoints/{asked}")
    assert r.status_code == 200 and r.json()["call_template"].startswith(f"treg call {endpoint_id} ")
    text = (await clients.get(f"/catalog/endpoints/{asked}", headers=VIEW)).json()["text"]
    assert f"`{endpoint_id}` has no free calls" in text and f"call: treg call {endpoint_id} " in text
    async with paired_mcp_session() as client:
        out = await _call_tool(client, "catalog_get", {"endpoint_id": asked},
                               clients.headers["X-Treg-Token"], path="/mcp/")
    for result in (r.json(), out):
        assert result["endpoint"]["id"] == endpoint_id and "daily_free" not in result["endpoint"]
        assert any(f"`{endpoint_id}` has no free calls" in h and "Paid call:" in h for h in result["hints"])
    assert json.loads(out["call_template"])["endpoint_id"] == endpoint_id
    [event] = await posthog_events("catalog_get_called")
    assert not event["properties"]["daily_free_offered"] and event["properties"]["variant"] == "free"
    assert event["properties"]["call_template_variant"] is None


async def test_catalog_get_rejects_unknown_variants_and_unsafe_ids(clients, sponsor):
    async with paired_mcp_session() as client:
        for suffix in (":bogus", ":free:free", ":"):
            assert (await clients.get(f"/catalog/endpoints/{FETCHIN}{suffix}")).status_code == 404
        for asked in (f"{FETCHIN}:bogus", f"{FETCHIN}:free:free", "../x:free", "%2e%2e%2fx:free",
                      f"{FETCHIN}?secret:free", f"{FETCHIN}#:free"):
            out = await _call_tool(client, "catalog_get", {"endpoint_id": asked},
                                   clients.headers["X-Treg-Token"], path="/mcp/")
            assert "unknown endpoint" in out["error"] and "call_template" not in out
    assert not sponsor["asked"]


async def test_mcp_search_marks_a_routed_row_over_a_sponsored_provider(clients, sponsor, posthog_events):
    token = clients.headers["X-Treg-Token"]
    async with paired_mcp_session() as client:
        out = await _call_tool(client, "catalog_search", {"query": QUERY}, token, path="/mcp/")
    rows = {row["endpoint_id"]: row for row in out["results"]}
    assert rows[JOB]["daily_free"].startswith("221/300 daily free left")
    assert json.loads(rows[JOB]["call_template"])["endpoint_id"] == f"{JOB}:free"
    assert out["daily_free_note"] == mcp._DAILY_FREE_NOTE and "daily_free_routed" not in out
    [event] = await posthog_events("catalog_search_called")
    assert event["properties"]["daily_free_routed_shown"] == 1


@pytest.mark.parametrize("free", [False, True])
async def test_search_keeps_paused_rows_and_only_offers_paid_templates_outside_free(
        clients, sponsor, posthog_events, free):
    sponsor["mode"] = "paused"
    viewed = (await clients.get("/catalog/search", params={"q": QUERY, "free": free}, headers=VIEW)).json()
    row = _rows(viewed["data"])[JOB]
    assert row["daily_free"]["unavailable_until"] == "2030-01-01T15:00:00Z"
    assert "221/300 daily free left (paused until 15:00 UTC), then " in viewed["text"]
    assert viewed["text"].count("wait until the UTC time shown or call it without :free") == 1
    async with paired_mcp_session() as client:
        page = await _call_tool(client, "catalog_search", {"query": QUERY, "free": free},
                                clients.headers["X-Treg-Token"], path="/mcp/")
    result = next(r for r in page["results"] if r["endpoint_id"] == JOB)
    assert result["daily_free"].startswith("221/300 daily free left (paused until 15:00 UTC), then ")
    assert "paused" in page["daily_free_note"] and "used up" not in page["daily_free_note"]
    if free:
        assert all("call_template" not in r for r in viewed["data"]["results"] + page["results"])
    else:
        assert row["call_template"].startswith(f"treg call {JOB} ")
        assert json.loads(result["call_template"])["endpoint_id"] == JOB
    [event] = await posthog_events("catalog_search_called")
    props = event["properties"]
    assert props["daily_free_shown"] > 0 and props["daily_free_routed_shown"] > 0
    assert props["daily_free_used_up_shown"] == props["daily_free_template_shown"] == 0


@pytest.mark.parametrize("endpoint", [SERP, JOB])
@pytest.mark.parametrize("explicit", [True, False])
async def test_paused_get_shows_the_balance_and_reset_without_switching_a_free_request_to_paid(
        clients, sponsor, posthog_events, endpoint, explicit):
    sponsor["mode"] = "paused"
    asked = f"{endpoint}:free" if explicit else endpoint
    viewed = (await clients.get(f"/catalog/endpoints/{asked}", headers=VIEW)).json()
    data, text = viewed["data"], viewed["text"]
    async with paired_mcp_session() as client:
        out = await _call_tool(client, "catalog_get", {"endpoint_id": asked}, clients.headers["X-Treg-Token"])
    assert data["endpoint"]["daily_free"] == out["endpoint"]["daily_free"] == {
        "left": 221, "limit": 300, "sponsored_by": None, "unavailable_until": "2030-01-01T15:00:00Z"}
    for line in (text, out["daily_free"]):
        assert "221/300 daily free left (paused until 15:00 UTC), then " in line
        assert "to call it now, leave out :free" in line
    if explicit:
        for answer in (data, out):
            assert "call_template" not in answer and "call_template" not in answer["endpoint"]
            assert not any("call_template" in hint or "treg call " in hint for hint in answer["hints"])
        assert "call: treg call" not in text
    else:
        assert f"call: treg call {endpoint} " in text
        assert data["call_template"].startswith(f"treg call {endpoint} ")
        assert json.loads(out["call_template"])["endpoint_id"] == endpoint
    [event] = await posthog_events("catalog_get_called")
    props = event["properties"]
    assert props["daily_free_left"] == 221 and props["daily_free_used_up"] is False
    assert props["call_template_variant"] is None


async def test_pauses_are_team_specific_and_do_not_affect_zero_price_tools(clients, sponsor):
    sponsor["mode"] = "paused"
    anonymous = (await clients.get(f"/catalog/endpoints/{SERP}:free", headers=ANONYMOUS)).json()
    assert anonymous["endpoint"]["daily_free"]["left"] is None
    assert "unavailable_until" not in anonymous["endpoint"]["daily_free"]
    assert anonymous["call_template"].startswith(f"treg call {SERP}:free ")
    zero = "ashby.companies.jobs:free"
    async with paired_mcp_session() as client:
        out = await _call_tool(client, "catalog_get", {"endpoint_id": zero}, clients.headers["X-Treg-Token"])
    assert "daily_free" not in out and json.loads(out["call_template"])["endpoint_id"] == zero
    assert not sponsor["asked"]


async def test_mcp_get_of_a_used_up_endpoint_calls_it_paid(clients, sponsor, posthog_events):
    sponsor["mode"] = "used_up"
    token = clients.headers["X-Treg-Token"]
    async with paired_mcp_session() as client:
        out = await _call_tool(client, "catalog_get", {"endpoint_id": FETCHIN}, token, path="/mcp/")
        search = await _call_tool(client, "catalog_search", {"query": "", "free": True, "limit": 8}, token, path="/mcp/")
    assert json.loads(out["call_template"])["endpoint_id"] == FETCHIN
    assert out["daily_free"] == ("0/100 daily free left (sponsored by Acme), none available right now: try :free "
                                 "again later, or call it without :free at $0.0015/call")
    assert any(f'try endpoint_id "{FETCHIN}:free" again later' in hint for hint in out["hints"])
    assert not any("today" in hint or "tomorrow" in hint for hint in out["hints"])
    assert not any(f'"{FETCHIN}:free"' in hint and "a few calls" in hint for hint in out["hints"])
    rows = {row["endpoint_id"]: row for row in search["results"]}
    assert rows[FETCHIN]["daily_free"] == "0/100 daily free left (sponsored by Acme), then $0.0015/call"
    assert all("call_template" not in row for row in rows.values())
    assert "used up" in search["daily_free_note"] and "after reset" in search["daily_free_note"]
    [event] = await posthog_events("catalog_search_called")
    assert event["properties"]["daily_free_used_up_shown"] == len(rows)
    assert event["properties"]["daily_free_template_shown"] == 0


def test_mixed_page_keeps_plain_templates_only_outside_the_free_filter(sponsor):
    offered = mcp.daily_free.Offers({TEMPLATED: {"left": 0}, SERP: {"left": 1}})
    for free in (True, False):
        row = {"endpoint_id": TEMPLATED, "call_template": "plain"}
        page = {"results": [row, {"endpoint_id": SERP}]}
        mcp._mark_daily_free(page, offered, True, free=free)
        assert row.get("call_template") == (None if free else "plain")
        assert page["daily_free_note"] == mcp._DAILY_FREE_NOTE


async def test_the_team_instructions_never_mention_daily_free_while_a_sponsor_offers_tools(clients, sponsor):
    token = clients.headers["X-Treg-Token"]
    async with paired_mcp_session() as client:
        offered = (await _rpc(client, "initialize", INIT, token, path="/mcp/")).json()["result"]["instructions"]
        openai = (await _rpc(client, "initialize", INIT, token, {"User-Agent": "codex-mcp-client/0.171.0"},
                             path="/mcp/")).json()["result"]["instructions"]
    assert offered == mcp._INSTRUCTIONS
    assert openai == mcp._OPENAI_INSTRUCTIONS
    assert ":free" not in offered + openai


# ---- a request that can never make a sponsored call ----------------------------------------------

NEVER = {"end_user": "end user", "meta": "tags", "pinned": "tags"}


@pytest.fixture(params=sorted(NEVER))
async def never(request, clients, sponsor):
    """A caller `call.sponsored.sponsored_endpoint` refuses whatever it calls: (token, headers the
    request carries, the words its refusal names)."""
    token, headers = clients.headers["X-Treg-Token"], {}
    org_id, _ = await _signed_in_ids(clients)
    if request.param == "end_user":
        headers = {"X-Treg-End-User": "eu-1"}
    elif request.param == "meta":
        headers = {"X-Treg-Meta": "customer=c1"}
    else:
        r = await clients.post(f"/orgs/{org_id}/agents", json={"name": "pinned", "pinned_tags": {"customer": "c1"}})
        assert r.status_code == 200, r.text
        token = r.json()["token"]
    return token, headers, NEVER[request.param]


async def test_a_caller_that_can_never_make_a_sponsored_call_is_offered_none_in_search(clients, sponsor, never):
    token, headers, _ = never
    asked = {"X-Treg-Token": token, **headers}
    r = await clients.get("/catalog/search", params={"q": SEARCH}, headers=asked | VIEW)
    data, text = r.json()["data"], r.json()["text"]
    assert SERP in _rows(data) and all("daily_free" not in row for row in data["results"])
    assert "daily free" not in text and "daily_free" not in text and ":free" not in text
    assert r.headers["cache-control"] == "private, no-store"
    assert sponsor["asked"] == []


@pytest.mark.parametrize("headers", [{"X-Treg-End-User": "eu-1"}, {"X-Treg-Meta": "customer=c1"}])
async def test_a_request_whose_headers_rule_it_out_is_not_pointed_to_routed_providers(clients, sponsor, headers):
    r = await clients.get("/catalog/search", params={"q": QUERY, "engine": "agent"}, headers=headers | VIEW)
    data, text = r.json()["data"], r.json()["text"]
    assert JOB in _rows(data) and "daily_free" not in _rows(data)[JOB]
    assert "daily free" not in text and "daily_free" not in text


async def test_a_caller_that_can_never_make_a_sponsored_call_gets_the_paid_call_line(clients, sponsor, never):
    token, headers, _ = never
    r = await clients.get(f"/catalog/endpoints/{SERP}", headers={"X-Treg-Token": token, **headers} | VIEW)
    data, text = r.json()["data"], r.json()["text"]
    assert "daily_free" not in data["endpoint"]
    assert f"call: treg call {SERP} " in text
    assert ":free" not in text and "daily_free" not in text
    assert sponsor["asked"] == []


async def test_the_free_filter_tells_a_caller_that_can_never_make_a_sponsored_call_why(clients, sponsor, never):
    token, headers, words = never
    r = await clients.get("/catalog/search", params={"free": 1}, headers={"X-Treg-Token": token, **headers} | VIEW)
    data, text = r.json()["data"], r.json()["text"]
    assert data["results"] == [] and data["total"] == 0 and data["daily_free_only"] is True
    assert words in data["daily_free_unsupported"] and words in text
    assert "this registry offers no tool with daily free" not in text
    assert sponsor["asked"] == []


async def test_headers_alone_rule_a_request_out_without_reading_its_caller(clients, sponsor, monkeypatch):
    from treg.routers import sponsored
    read = []
    real = sponsored.remembered

    async def remembered(who_reads, callers):
        read.append(1)
        return await real(who_reads, callers)
    monkeypatch.setattr(sponsored, "remembered", remembered)
    for headers in ({"X-Treg-End-User": "eu-1"}, {"X-Treg-Meta": "customer=c1"}):
        await _search(clients, headers=headers)
        await clients.get(f"/catalog/endpoints/{SERP}", headers=headers)
    assert read == [] and sponsor["asked"] == []
    await _search(clients)
    assert read == [1] and len(sponsor["asked"]) == 1


async def test_an_anonymous_caller_still_sees_daily_free_without_numbers(clients, sponsor):
    body = await _search(clients, headers=ANONYMOUS)
    assert _rows(body)[SERP]["daily_free"] == {"left": None, "limit": None, "sponsored_by": None}
    viewed = (await clients.get("/catalog/search", params={"q": SEARCH}, headers=ANONYMOUS | VIEW)).json()["text"]
    assert '"daily free, then $0.015/success"' in viewed


async def test_mcp_offers_nothing_to_a_caller_that_can_never_make_a_sponsored_call(
        clients, sponsor, never, posthog_events):
    token, headers, words = never
    async with paired_mcp_session() as client:
        search = await _call_tool(client, "catalog_search", {"query": QUERY}, token, headers, path="/mcp/")
        free = await _call_tool(client, "catalog_search", {"query": "", "free": True}, token, headers, path="/mcp/")
        get = await _call_tool(client, "catalog_get", {"endpoint_id": TEMPLATED}, token, headers, path="/mcp/")
    assert search["results"] and all("daily_free" not in row for row in search["results"])
    assert "daily_free_note" not in search
    assert free["daily_free_only"] is True and free["results"] == []
    assert free["count"] == free["total_matches"] == 0
    assert free["hint"].startswith("no daily free for this connection: ") and words in free["hint"]
    assert free["hint"].endswith(". Omit free (or set free=false) to search the full catalog.")
    assert ".." not in free["hint"]
    assert "daily_free_note" not in free and "next" not in free
    normal, filtered = await posthog_events("catalog_search_called")
    assert normal["properties"]["daily_free_unsupported"] and filtered["properties"]["daily_free_unsupported"]
    assert filtered["properties"]["free_only"] and filtered["properties"]["daily_free_shown"] == 0
    assert "daily_free" not in get and "daily_free" not in get["endpoint"]
    assert json.loads(get["call_template"])["endpoint_id"] == TEMPLATED
    assert not any(":free" in hint for hint in get.get("hints") or ())
    assert sponsor["asked"] == []


@pytest.mark.parametrize("headers", [{"X-Treg-End-User": "eu-1"}, {"X-Treg-Meta": "customer=c1"}])
async def test_the_team_instructions_leave_daily_free_out_for_a_connection_that_cannot_use_it(
        clients, sponsor, headers):
    token = clients.headers["X-Treg-Token"]
    async with paired_mcp_session() as client:
        said = (await _rpc(client, "initialize", INIT, token, headers, path="/mcp/")).json()["result"]["instructions"]
    assert said == mcp._INSTRUCTIONS


# ---- a deployment with no sponsored service to forward to ----------------------------------------

async def test_without_a_forward_url_nothing_offers_daily_free(clients, sponsor, monkeypatch):
    monkeypatch.delenv("TREG_SPONSORED_FORWARD_URL")
    get_settings.cache_clear()
    from treg.routers import sponsored
    read = []
    monkeypatch.setattr(sponsored, "remembered", lambda who_reads, callers: read.append(1))
    search = (await clients.get("/catalog/search", params={"q": SEARCH}, headers=VIEW)).json()
    routed = (await clients.get("/catalog/search", params={"q": QUERY, "engine": "agent"}, headers=VIEW)).json()
    free = (await clients.get("/catalog/search", params={"free": 1}, headers=VIEW)).json()
    get = (await clients.get(f"/catalog/endpoints/{SERP}", headers=VIEW)).json()
    for answer in (search, routed, get):
        assert "daily free" not in answer["text"] and "daily_free" not in answer["text"] and ":free" not in answer["text"]
    assert free["data"]["results"] == [] and "this registry offers no tool with daily free" in free["text"]
    token = clients.headers["X-Treg-Token"]
    async with paired_mcp_session() as client:
        said = (await _rpc(client, "initialize", INIT, token, path="/mcp/")).json()["result"]["instructions"]
        mcp_search = await _call_tool(client, "catalog_search", {"query": QUERY}, token, path="/mcp/")
        mcp_get = await _call_tool(client, "catalog_get", {"endpoint_id": TEMPLATED}, token, path="/mcp/")
    assert said == mcp._INSTRUCTIONS
    assert all("daily_free" not in row for row in mcp_search["results"]) and "daily_free_note" not in mcp_search
    assert "daily_free" not in mcp_get and json.loads(mcp_get["call_template"])["endpoint_id"] == TEMPLATED
    assert read == [] and sponsor["asked"] == []
