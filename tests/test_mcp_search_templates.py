"""Team MCP search prices, templates and catalog argument validation."""

from __future__ import annotations

import json
import re
from dataclasses import replace
from urllib.parse import urlencode

import pytest

from test_catalog_params import _upstream, tavily_on as tavily_on
from test_cli_discovery_analytics import CLI
from test_daily_free_catalog import JOB, LINKEDIN_JOB, SEARCH as FREE_SEARCH, sponsor as sponsor
from test_mcp_directory import _call_tool, _rpc, paired_mcp_session
from test_mcp_search_byok import _add_connected_tool, _org_and_user

from treg import archive, audit, mcp, oauth_providers
from treg.application.call import cost as call_cost, resolve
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
    ({}, {"reported_charge": {"path": "total"}}),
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
    def template(_ep, **kwargs):
        if broken:
            raise ValueError("malformed catalog example")
        return ""

    monkeypatch.setattr(mcp, "_mcp_call_template", template)
    out = {"results": [{"endpoint_id": "treg.instagram.user.profile"}], "next": "catalog_get"}
    mcp._attach_search_templates(out)
    assert out == {"results": [{"endpoint_id": "treg.instagram.user.profile"}], "next": "catalog_get"}


def _list_experiment(monkeypatch, arm="output_only"):
    weight = 100 if arm == "output_only" else 0
    config = {"mcp_routed_list_template": {"arms": {"control": 100 - weight, "output_only": weight},
                                           "salt": "list-template"}}
    monkeypatch.setattr(get_settings(), "output_experiments", json.dumps(config) if arm else "")


@pytest.mark.parametrize(("endpoint_id", "arm", "projected"), [
    ("treg.people.search", None, False),
    ("treg.people.search", "control", False),
    ("treg.people.search", "output_only", True),
    ("treg.companies.search", "output_only", True),
    ("treg.web.search", "output_only", True),
    ("treg.people.email.verify", "output_only", False),
    ("treg.ai-search.chatgpt.scrape", "output_only", False),  # optional sources
    ("coingecko.search.trending", "output_only", False),
])
async def test_routed_list_templates_follow_the_callers_arm(
        clients, monkeypatch, posthog_events, endpoint_id, arm, projected):
    _list_experiment(monkeypatch, arm)
    token = clients.headers["X-Treg-Token"]
    async with paired_mcp_session() as client:
        page = await _call_tool(client, "catalog_search", {"query": endpoint_id}, token)
        got = await _call_tool(client, "catalog_get", {"endpoint_id": endpoint_id}, token)
    row = next(r for r in page["results"] if r["endpoint_id"] == endpoint_id)
    plain = mcp._mcp_call_template(store.load().by_id[endpoint_id])
    for template in (row["call_template"], got["call_template"]):
        if projected:
            assert json.loads(template) == json.loads(plain) | {"response_fields": ["output"]}
        else:
            assert template == plain and "response_fields" not in json.loads(template)
    for event in ("catalog_search_called", "catalog_get_called"):
        captured, = await posthog_events(event)
        assert captured["properties"].get("exp_mcp_routed_list_template") == arm


async def test_routed_list_templates_keep_the_selection_on_free_calls(clients, sponsor, monkeypatch):
    _list_experiment(monkeypatch)
    token = clients.headers["X-Treg-Token"]
    async with paired_mcp_session() as client:
        page = await _call_tool(client, "catalog_search", {"query": "", "free": True}, token)
        rows = {r["endpoint_id"]: r for r in page["results"]}
        for endpoint_id in (JOB, LINKEDIN_JOB):
            free_id = f"{endpoint_id}:free"
            got = await _call_tool(client, "catalog_get", {"endpoint_id": free_id}, token)
            for answer in (rows[endpoint_id], got):
                args = json.loads(answer["call_template"])
                assert args["endpoint_id"] == free_id
                if endpoint_id == JOB:
                    assert args["response_fields"] == ["output"]
                else:
                    assert "response_fields" not in args


def test_routed_list_selection_requires_the_route_and_its_contract():
    cat = store.load()
    ep = cat.by_id["treg.web.search"]
    arms = {"mcp_routed_list_template": "output_only"}
    child = cat.by_id[ep["routed_children"][0]]
    assert mcp._template_response_fields(cat, child, arms) is None
    assert mcp._template_response_fields(replace(cat, contracts={}), ep, arms) is None


def test_routed_list_selection_never_supplies_missing_inputs_or_changes_media_or_recovery():
    cat = store.load()
    ep = cat.by_id["treg.web.search"]
    arms = {"mcp_routed_list_template": "output_only"}
    assert mcp._search_call_template(cat, ep | {"test_request": {}}, arms=arms) is None
    assert "response_fields" not in json.loads(mcp._mcp_call_template(ep, media=True, response_fields=["output"]))
    assert "response_fields" not in json.loads(mcp._recovery_call_template(ep, "body"))


async def test_routed_list_template_projects_only_the_mcp_reply(clients, tavily_on, monkeypatch):
    _list_experiment(monkeypatch)
    monkeypatch.setattr(get_settings(), "archive_mode", "shadow")
    raw = {"results": [{"title": "Example"}], "usage": {"credits": 1}, "extra": "provider detail"}
    seen = _upstream(monkeypatch, raw)
    token = clients.headers["X-Treg-Token"]
    async with paired_mcp_session() as client:
        got = await _call_tool(client, "catalog_get", {"endpoint_id": "treg.web.search"}, token)
        args = json.loads(got["call_template"])
        args["params"]["q"] = "example query"
        reply = await _call_tool(client, "call", args, token)
        assert reply["projection"]["applied"] and reply["body"].keys() == {"output", "_treg"}
        assert reply["body"]["output"]["results"] == raw["results"]
        assert reply["body"]["_treg"]["served_by"] == "tavily.web.search"
        await archive.drain()
        await audit.drain()
        saved = await _call_tool(client, "call_result", {"call_id": reply["call_id"]}, token)
    assert json.loads(saved["result"]["response"]["body_text"]) == raw
    full = await clients.post("/call/treg.web.search", json=args["params"])
    assert full.json()["raw"] == raw and full.json()["output"] == reply["body"]["output"]
    assert len(seen) == 2 and seen[0] == seen[1]


async def test_routed_list_experiment_stays_off_cli_views_and_events(clients, monkeypatch, posthog_events):
    _list_experiment(monkeypatch)
    headers = CLI | {"X-Treg-View": "1"}
    for path in ("/catalog/search?q=treg.web.search", "/catalog/endpoints/treg.web.search"):
        answer = await clients.get(path, headers=headers)
        assert answer.is_success and "response_fields" not in answer.text
    for event in ("catalog_search_called", "catalog_get_called"):
        captured, = await posthog_events(event)
        assert captured["properties"]["source"] == "cli"
        assert "exp_mcp_routed_list_template" not in captured["properties"]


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
        "dataforseo.on-page-content-parsing-live",
        "dataforseo.serp-bing-locations-country",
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


def test_template_expands_only_required_object_properties_for_the_selected_authorization():
    ep = {"id": "example.video", "method": "POST", "authorization_method": "oauth", "input": {"body": {
        "input": {"type": "object", "required": True, "properties": {
            "prompt": {"type": "string", "required": True, "example": "Sunrise",
                       "authorization_methods": ["oauth"]},
            "settings": {"type": "object", "required": True, "properties": {
                "image": {"type": "string", "required": False},
                "key": {"type": "string", "required": True, "authorization_methods": ["other"]},
            }},
            "distribution": {"type": "object", "required": True},
        }},
    }}}
    assert json.loads(mcp._mcp_call_template(ep))["params"] == {
        "input": {"prompt": "Sunrise", "settings": "<object>", "distribution": "<object>"},
    }


def test_model_only_video_template_uses_a_prompt_unless_another_input_is_required():
    fields = {"model": {"type": "string", "required": True, "example": "model-a"},
              "prompt": {"type": "string", "required": False, "example": "Sunrise"}}
    ep = {"platform": "video-gen", "method": "POST", "input": {"body": fields}}
    assert store.call_template_parts(ep).body == {"model": "model-a", "prompt": "Sunrise"}
    fields["input_references"] = {"type": "array", "required": True, "example": ["clip"]}
    assert store.call_template_parts(ep).body == {"model": "model-a", "input_references": ["clip"]}


@pytest.mark.parametrize(("eid", "quote", "ceiling", "selectors"), [
    ("openrouter.video-gen.seedance-2-6", 1.01088, 39.81, ("duration", "resolution")),
    ("minimax.video-gen.h3.generate", 0.25, 1.96, ("duration",)),
])
async def test_video_search_and_get_quote_a_clip_and_keep_the_fallback_hold(clients, eid, quote, ceiling, selectors):
    token = clients.headers["X-Treg-Token"]
    async with paired_mcp_session() as client:
        page = await _call_tool(client, "catalog_search", {"query": eid}, token)
        got = await _call_tool(client, "catalog_get", {"endpoint_id": eid}, token)
    row = next(r for r in page["results"] if r["endpoint_id"] == eid)
    assert row["call_template"] == got["call_template"]
    assert row["usd_per_call"] == got["usd_per_call"] == quote
    cat = store.load()
    ep = cat.by_id[eid]
    body = json.loads(row["call_template"])["params"]
    assert float(call_cost.table_price(ep, {"body": body})) == quote
    for field in selectors:
        omitted = {k: v for k, v in body.items() if k != field}
        assert float(call_cost.table_price(ep, {"body": omitted})) == ceiling


@pytest.mark.parametrize(("eid", "quote"), [
    ("replicate.video-gen.kling-4-5-preview", 0.985),
    ("replicate.video-gen.veo-3.1-fast", 1.2),
    ("replicate.video-gen.seedance-1-lite", 0.18),
    ("minimax.video-gen.from_image", 0.28),
    ("reapi.video-gen.seedance-2-5", 1.33415),
    ("reapi.video-gen.seedance-2-5.unrestricted", 1.33415),
])
def test_video_quote_uses_declared_defaults_over_cheaper_verification_settings(eid, quote):
    cat = store.load()
    ep = cat.by_id[eid]
    assert float(call_cost.table_price(ep, ep["test_request"])) < quote
    assert cat.advertised_usd(cat.cost_view(ep["cost"], ep["provider"])) == quote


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
