"""Team MCP search prices, templates and catalog argument validation."""

from __future__ import annotations

import json
import re
from dataclasses import replace
from urllib.parse import urlencode

import pytest

from test_daily_free_catalog import SEARCH as FREE_SEARCH, sponsor as sponsor
from test_mcp_directory import _call_tool, _rpc, paired_mcp_session
from test_mcp_search_byok import _add_connected_tool, _org_and_user

from treg import mcp, oauth_providers
from treg.application.call import resolve
from treg.config import get_settings
from treg.domain.catalog import store


@pytest.mark.parametrize(("ep", "cost", "expected"), [
    ({"kind": "routed", "cost_range_usd": [0, 0.05]}, {"usd_min": 0.01, "usd": 0.02}, [0.0, 0.05]),
    ({}, {"usd_min": 0.000000001, "usd_default": 0.01, "usd": 0.02000000001}, [0.000000001, 0.02]),
    ({"kind": "routed"}, {"usd_min": 0.01, "usd": 0.02}, None),
    ({}, {"usd_min": 0.01, "usd": 0.01000000001}, None),
    ({}, {"usd_min": 0.02, "usd": 0.01}, None),
    ({}, {"usd": 0.01}, None),
])
def test_search_price_range_uses_routed_quotes_or_table_bounds(ep, cost, expected):
    assert mcp._search_usd_range(ep, cost) == expected
    assert mcp._search_price_fields(ep, cost) == (
        {"usd_range": expected, "price_varies": True} if expected else {}
    )


@pytest.mark.parametrize("bounds", [[], [1], [1, 2, 3], "12", [None, 1], [False, 1], ["0", 1],
                                    [float("nan"), 1], [0, float("inf")]])
def test_search_rejects_invalid_quote_bounds(bounds):
    assert mcp._search_usd_range({"kind": "routed", "cost_range_usd": bounds}, {}) is None


@pytest.mark.parametrize(("ep", "cost"), [
    ({"kind": "routed", "miss_billed_by": ["provider"]}, {}),
    ({}, {"varies": True}),
    ({}, {"display_suffix": "+"}),
    ({}, {"display_prefix": "up to "}),
    ({}, {"type": "per_result"}),
    ({}, {"unit": "character"}),
    ({}, {"unit": "utf8_byte"}),
    ({}, {"usage": {"unit": "token"}}),
    ({}, {"quantity": {"param": "count"}}),
    ({}, {"reported_charge": {"path": "total"}}),
    ({}, {"settle": "modifiers"}),
    ({}, {"contactout": {"job": "enrich"}}),
    ({}, {"table": [{"times": "seconds"}]}),
    ({"price": {"rates": {"input": "0.01"}}}, {}),
    ({"price": {"table": [{"times": "duration"}]}}, {}),
    ({"reserve": {"rows": {"max": 10}}}, {}),
    ({"settle": {"reported": {"header": "charge"}}}, {}),
])
def test_search_marks_variable_charges_even_without_a_range(ep, cost):
    assert mcp._search_price_fields(ep, {"type": "per_call", **cost}) == {"price_varies": True}


@pytest.mark.parametrize("cost", [
    {}, {"type": "free", "unit": "character"}, {"type": "per_success", "usd": 0.01},
    {"type": "per_call", "contactout": {"job": "reverse"}},
    {"type": "per_call", "table": [{"value": 1}], "usd_min": 0.01, "usd": 0.01},
])
def test_search_omits_extra_price_fields_for_fixed_or_unknown_costs(cost):
    assert mcp._search_price_fields({}, cost) == {}


@pytest.mark.parametrize("sort", [None, "newest"])
async def test_daily_free_search_keeps_the_paid_quote_and_no_template_guidance(clients, sponsor, sort):
    token = clients.headers["X-Treg-Token"]
    args = {"query": FREE_SEARCH, "free": True, "limit": 1, "sort": sort}
    async with paired_mcp_session() as client:
        out = await _call_tool(client, "catalog_search", args, token, path="/mcp/")
    [row] = out["results"]
    assert out["daily_free_only"] is True and row["daily_free"]
    assert row["usd_per_call"] > 0
    assert {"call_template", "usd_range", "price_varies"}.isdisjoint(row)
    assert out["next"].startswith("catalog_get(endpoint_id)")
    assert "$0.01" in out["next"] and "batch loop" in out["next"]


def test_templates_attach_to_eligible_rows_only(monkeypatch):
    cat = store.load()
    routed = cat.by_id["treg.instagram.user.profile"]
    sole_direct = cat.by_id["crawl4ai.packages.package.info"]
    multi_direct = cat.by_id["adyntel.meta-ads.library.search"]
    child = cat.by_id[routed["routed_children"][0]]
    team = cat.by_id["crawl4ai.watch.list"]
    caller = cat.by_id["crawl4ai.watch.update"]
    multipart = cat.by_id["fishaudio.voices.create"]
    hub = {**sole_direct, "id": "test-hub.catalog-row", "kind": "hub"}
    with_hub = replace(cat, by_id={**cat.by_id, hub["id"]: hub})
    monkeypatch.setattr(store, "load", lambda: with_hub)

    rows = [
        {"endpoint_id": ep["id"]}
        for ep in (routed, sole_direct, multi_direct, child, team, caller, multipart, hub)
    ]
    rows.extend([{"endpoint_id": sole_direct["id"], "kind": "hub"}, {"endpoint_id": "unknown.row"}])
    rows[0]["usd_per_call"] = None
    out = {"results": rows, "hint": "search hint", "next": "catalog_get"}
    mcp._attach_search_templates(out)

    for row in rows[:2]:
        assert json.loads(row["call_template"])["endpoint_id"] == row["endpoint_id"]
    assert all("call_template" not in row for row in rows[2:])
    assert rows[0]["usd_per_call"] is None and out["hint"] == "search hint"
    assert all(term in out["next"] for term in (
        "call_template", "real inputs", "usd_per_call is fixed", "max_cost_usd",
        "price_varies", "catalog_get", "optional parameters", "full provider ranking", "pricing details",
    ))

    ineligible = {"results": [{"endpoint_id": multi_direct["id"]}, {"endpoint_id": child["id"]}], "next": "catalog_get"}
    mcp._attach_search_templates(ineligible)
    assert ineligible["next"] == "catalog_get"
    assert all("call_template" not in row for row in ineligible["results"])


@pytest.mark.parametrize("broken", [False, True])
def test_no_guidance_when_no_template_can_be_attached(monkeypatch, broken):
    def template(_ep):
        if broken:
            raise ValueError("malformed catalog example")
        return ""

    monkeypatch.setattr(mcp, "_mcp_call_template", template)
    out = {"results": [{"endpoint_id": "treg.instagram.user.profile"}], "next": "catalog_get"}
    mcp._attach_search_templates(out)
    assert out == {"results": [{"endpoint_id": "treg.instagram.user.profile"}], "next": "catalog_get"}


async def test_team_search_keeps_connected_key_guidance_and_end_user_boundary(clients):
    _, org_id = await _org_and_user(clients)
    hunter = oauth_providers.REGISTRY["hunter"]
    await _add_connected_tool(org_id, name="manual-hunter", base_url=hunter.base_url + "/", secret_kind="env")
    token = clients.headers["X-Treg-Token"]
    async with paired_mcp_session() as client:
        result = await _rpc(client, "tools/call", {
            "name": "catalog_search", "arguments": {"query": "find work email", "limit": 25},
        }, token, path="/mcp/")
        direct = await _call_tool(client, "catalog_search", {
            "query": "hunter email finder", "limit": 25,
        }, token, path="/mcp/")
        multi = await _call_tool(client, "catalog_search", {
            "query": "adyntel meta ads library", "limit": 10,
        }, token, path="/mcp/")
    hunter_row = next(row for row in direct["results"] if row["endpoint_id"] == "hunter.people.email.find")
    assert "call_template" not in hunter_row
    adyntel_row = next(row for row in multi["results"] if row["endpoint_id"] == "adyntel.meta-ads.library.search")
    assert "call_template" not in adyntel_row
    cat = store.load()
    payload = result.json()["result"]
    for out in (json.loads(payload["content"][0]["text"]), payload["structuredContent"]):
        rows = {row["endpoint_id"]: row for row in out["results"]}
        routed = rows["treg.people.email.find"]
        assert routed["own_key"] is True and routed["no_key_needed"] is True
        ep = cat.by_id[routed["endpoint_id"]]
        assert routed["usd_range"] == ep["cost_range_usd"] and routed["price_varies"] is True
        assert routed["usd_per_call"] == cat.advertised_usd(cat.cost_view(ep["cost"], ep["provider"]))
        assert json.loads(routed["call_template"])["endpoint_id"] == routed["endpoint_id"]
        assert "connected account or key automatically" in out["hint"]
        assert "max_cost_usd" in out["next"]

    # End-user sessions receive static templates for callable rows, omit team own_key marks,
    # and skip sole-vendor team-account rows that end users cannot call (403 end_user_own_account).
    team_acct = cat.by_id["brightdata.account.datasets.list"]
    assert mcp._search_call_template(cat, team_acct, end_user=False) is not None
    assert mcp._search_call_template(cat, team_acct, end_user=True) is None
    async with paired_mcp_session() as client:
        end_user = await _rpc(client, "tools/call", {
            "name": "catalog_search", "arguments": {"query": "find work email", "limit": 25},
        }, token, path="/mcp/", extra_headers={"X-Treg-End-User": "customer-1"})
        eu_acct = await _rpc(client, "tools/call", {
            "name": "catalog_search", "arguments": {"query": "brightdata account datasets", "limit": 10},
        }, token, path="/mcp/", extra_headers={"X-Treg-End-User": "customer-1"})
    eu_out = end_user.json()["result"]["structuredContent"]
    eu_routed = next(row for row in eu_out["results"] if row["endpoint_id"] == "treg.people.email.find")
    assert json.loads(eu_routed["call_template"])["endpoint_id"] == "treg.people.email.find"
    assert "own_key" not in eu_routed
    assert "connected account or key automatically" not in (eu_out.get("hint") or "")
    eu_acct_rows = {row["endpoint_id"]: row for row in eu_acct.json()["result"]["structuredContent"]["results"]}
    if team_acct["id"] in eu_acct_rows:
        assert "call_template" not in eu_acct_rows[team_acct["id"]]


_PLACEHOLDER = re.compile(r"<[^<>]+>")


def _without_placeholders(value):
    if isinstance(value, dict):
        return {key: _without_placeholders(item) for key, item in value.items()
                if not isinstance(item, str) or not _PLACEHOLDER.fullmatch(item)}
    if isinstance(value, list):
        return [_without_placeholders(item) for item in value
                if not isinstance(item, str) or not _PLACEHOLDER.fullmatch(item)]
    return value


def _argument_refusals(cat, ep, args, *, check_runtime: bool = True):
    reads_query = ep["method"] in ("GET", "HEAD", "DELETE")
    query = args.get("params" if reads_query else "query") or {}
    pairs = tuple((name, encoded) for name, value in query.items() if value is not None
                  for encoded in store.query_values(ep, name, value))
    body = args.get("body", None if reads_query else args.get("params"))
    body_type = (ep.get("input") or {}).get("bodyType")
    if body is None:
        sent = b"" if (reads_query or body_type == "form") else b"{}"
    elif body_type == "form":
        sent = urlencode({key: str(value).lower() if isinstance(value, bool) else value
                          for key, value in body.items()}, doseq=True).encode()
    else:
        sent = (body if isinstance(body, str) else json.dumps(body)).encode()
    query_values = resolve.QueryValues(pairs)
    refusals = [refusal for refusal in (
        resolve._query_refusal(ep, query_values), resolve._body_refusal(ep, sent),
    ) if refusal is not None]
    if check_runtime:
        try:
            resolve._enforce_catalog_query(ep, query_values, bool(sent))
        except resolve.ResolutionFailed as exc:
            refusals.append(exc.detail)
        if ep.get("kind") != "routed":
            provider = oauth_providers.get(ep.get("provider") or "")
            if provider is not None and provider.base_url:
                try:
                    resolve._marketplace_upstream(ep, provider, dict(pairs))
                except resolve.ResolutionFailed as exc:
                    refusals.append(exc.detail)
            if cat.platform_eligible(ep):
                try:
                    resolve._enforce_platform_request(ep, sent, headers={}, query=query_values)
                except resolve.ResolutionFailed as exc:
                    refusals.append(exc.detail)
    return tuple(refusals)


def test_search_template_excludes_multi_vendor_broken_paused_and_unsatisfied_platform_rows(monkeypatch):
    cat = store.load()
    for excluded_id in (
        "adyntel.meta-ads.library.search",
        "fishaudio.tts.s2-1-pro",
        "fishaudio.voices.update",
        "openmart.businesses.lookup.openmart",
        "openmart.businesses.lookup.google-place",
        "dataforseo.x.on-page-content-parsing-live",
        "dataforseo.x.serp-bing-locations-country",
        "millionphones.people.contact.get",
        "trestleiq.people.phone.verify",
        "trestleiq.people.contact.verify",
    ):
        assert mcp._search_call_template(cat, cat.by_id[excluded_id]) is None
    sole = cat.by_id["coingecko.search.trending"]
    assert json.loads(mcp._search_call_template(cat, sole)) == {
        "endpoint_id": "coingecko.search.trending",
    }
    retired = next(ep for ep in cat.by_id.values() if ep.get("status") == "retired")
    assert not mcp._search_template_eligible(cat, retired)
    assert mcp._search_template_eligible(cat, sole)
    monkeypatch.setattr(get_settings(), "paused_providers", sole["provider"])
    assert not mcp._search_template_eligible(cat, sole)


def test_catalog_search_templates_are_json_and_concrete_values_meet_declarations():
    cat = store.load()
    emitted = []
    for ep in cat.by_id.values():
        if template := mcp._search_call_template(cat, ep):
            emitted.append((ep, template))
    assert emitted
    broken, refused, placeholders = {}, {}, {}
    for ep, template in emitted:
        if ep.get("kind") != "routed":
            assert store.routed_parent(cat, ep.get("capability")) is None, ep["id"]
            assert not mcp._has_active_siblings(cat, ep), ep["id"]
        try:
            args = json.loads(template)
            assert args["endpoint_id"] == ep["id"]
        except (AssertionError, AttributeError, KeyError, TypeError, ValueError) as exc:
            broken[ep["id"]] = str(exc)
            continue
        if failure := _argument_refusals(cat, ep, args):
            decl_only = _argument_refusals(cat, ep, args, check_runtime=False)
            runtime_only = tuple(f for f in failure if f not in decl_only)
            if runtime_only:
                refused[ep["id"]] = runtime_only
            elif concrete_failure := _argument_refusals(cat, ep, _without_placeholders(args),
                                                        check_runtime=False):
                refused[ep["id"]] = concrete_failure
            else:
                placeholders[ep["id"]] = failure
    print(f"{len(emitted)} emitted, {len(emitted) - len(broken)} valid JSON, "
          f"{len(emitted) - len(broken) - len(refused) - len(placeholders)} raw declaration passes, "
          f"{len(placeholders)} placeholder refusals, {len(refused)} concrete/runtime refusals")
    assert not broken, broken
    assert not refused, refused
