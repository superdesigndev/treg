"""The team MCP `call` tool must not lose what the caller sent.

Two ways it did: an argument the tool does not declare (`data`, the CLI's flag name) was silently
dropped by the argument model, so a POST went out with an empty body and the provider answered
"POST Data Is Empty"; and a non-ASCII `idempotency_key` failed the tool before any request,
because the in-process client's ASCII header block refused the value.
"""

from __future__ import annotations

import json

import pytest

from treg import mcp


async def _own_echo_tool(clients) -> None:
    sid = (await clients.post("/secrets", json={"name": "echo-k", "value": "SEK"})).json()["id"]
    r = await clients.post("/tools", json={"name": "edge", "base_url": "https://api.edge.example",
                                           "secret_id": sid})
    assert r.status_code == 200, r.text


async def test_unknown_call_argument_is_refused_by_name(clients):
    from test_mcp_directory import _call_tool, paired_mcp_session

    await _own_echo_tool(clients)
    async with paired_mcp_session() as session:
        out = await _call_tool(session, "call",
                               {"endpoint_id": "edge/echo", "data": {"keywords": ["coffee"]}},
                               clients.headers["X-Treg-Token"], path="/mcp/")
    assert "data" in out["error"], out
    assert "body" in out["hint"] and "params" in out["hint"], out
    assert "status" not in out  # nothing was relayed


async def _refused_hint(tool, arguments, *unknown, path="/mcp/"):
    from test_mcp_directory import _rpc, paired_mcp_session

    args = {**arguments, **dict.fromkeys(unknown, "private-value")}
    async with paired_mcp_session() as session:
        response = await _rpc(session, "tools/call", {"name": tool, "arguments": args},
                              "opaque-test-token", path=path)
    result = response.json()["result"]
    assert result["isError"] is True
    out = result["structuredContent"]
    assert json.loads(result["content"][0]["text"]) == out
    assert out["endpoint_id"] == arguments.get("endpoint_id")
    assert out["error"] == f"{tool} does not take {', '.join(map(repr, sorted(unknown)))}; nothing was sent"
    assert out["hint"].startswith("arguments are ")
    assert "private-value" not in out["hint"] and "private-value" not in out["error"]
    return out["hint"]


@pytest.mark.parametrize("tool", ["call", "call_media"])
@pytest.mark.parametrize("alias", ["tool", "tool_id", "endpoint"])
async def test_endpoint_alias_is_corrected_but_never_accepted(tool, alias):
    hint = await _refused_hint(tool, {}, alias)
    assert f"Use `endpoint_id` instead of `{alias}`" in hint
    assert "`catalog_search`" in hint


@pytest.mark.parametrize("endpoint_id", ["  ", 42])
async def test_aliases_are_sorted_when_endpoint_id_is_unusable(endpoint_id):
    hint = await _refused_hint("call", {"endpoint_id": endpoint_id}, "tool_id", "endpoint", "tool")
    assert "Use `endpoint_id` instead of `endpoint`, `tool`, `tool_id`" in hint


async def test_flat_query_keys_get_exact_placements_and_still_emit_refusal(posthog_events):
    args = {"endpoint_id": "anyapi.youtube.search"}
    hint = await _refused_hint("call", args, "max_items", "jq", "fields", "tool")
    assert "`jq` in `query.jq`" in hint and "`max_items` in `query.max_items`" in hint
    assert "`query={...}`" in hint and "`body={...}`" in hint
    assert "query.fields" not in hint and "provider's own fields parameter" in hint
    assert "catalog_search" not in hint
    event, = await posthog_events("mcp_call_refused")
    assert event["properties"]["failure_kind"] == "unknown_argument"
    assert event["properties"]["unknown_arguments"] == ["fields", "jq", "max_items", "tool"]
    assert "private-value" not in json.dumps(event)


async def test_optional_query_does_not_switch_the_suggested_body_slot():
    hint = await _refused_hint("call", {"endpoint_id": "anyapi.youtube.search"}, "cursor", "jq")
    assert "`params.cursor`" in hint and "`query.jq`" in hint
    assert "`params={...}`" in hint and "`body={...}`" not in hint


@pytest.mark.parametrize(("endpoint", "key", "slot"), [
    ("treg.google.serp.organic", "q", "params"),
    ("akta.x.request-status", "request_id", "params"),
    ("crawl4ai.watch.budget.add", "label", "query"),
    ("crawl4ai.watch.budget.add", "credits", "body"),
    ("fishaudio.voices.create", "title", "form"),
    ("fishaudio.tts.s2-1-pro", "model", "headers"),
])
async def test_flat_catalog_arguments_follow_the_call_template(endpoint, key, slot):
    hint = await _refused_hint("call", {"endpoint_id": endpoint}, key)
    assert f"`{key}` in `{slot}.{key}`" in hint


async def test_multipart_files_and_array_bodies_do_not_get_object_placements():
    file_only = await _refused_hint("call", {"endpoint_id": "fishaudio.voices.create"}, "voices")
    assert "form.voices" not in file_only and "uploads=[...]" in file_only
    mixed = await _refused_hint("call", {"endpoint_id": "fishaudio.voices.create"}, "title", "voices")
    assert "`title` in `form.title`" in mixed and "form.voices" not in mixed and "uploads=[...]" in mixed
    array_body = await _refused_hint("call", {"endpoint_id": "dataforseo.web.backlinks.summary"}, "target")
    assert "params.target" not in array_body and "body.target" not in array_body and "`params=[...]`" in array_body


def test_ambiguous_and_unrecognized_keys_fall_back_to_catalog_input_hint(monkeypatch):
    ep = {
        "id": "sample.create", "method": "POST", "path": "/{parent}",
        "input": {"queryParams": {"item": {}}, "body": {"properties": {"item": {}, "title": {}}}},
    }
    monkeypatch.setattr(mcp, "_refusal_endpoint", lambda _: (ep, None))
    args = {"endpoint_id": ep["id"], "item": "private-value", "input": {"title": "private-value"}}
    out = mcp._unknown_argument_refusal("call", args, ["input", "item"], ["endpoint_id"], mcp._TEAM_SURFACE)
    assert out["hint"] == "arguments are endpoint_id. " + mcp._catalog_input_hint(ep, "POST")
    args["parent"] = "private-value"
    out = mcp._unknown_argument_refusal("call", args, ["input", "item", "parent"], ["endpoint_id"], mcp._TEAM_SURFACE)
    assert "`query.parent`" in out["hint"]
    assert ".item" not in out["hint"] and ".input" not in out["hint"]
    assert "private-value" not in json.dumps(out)


async def test_only_four_exact_placements_are_shown_even_with_other_unknown_keys():
    hint = await _refused_hint("call", {"endpoint_id": "treg.google.serp.organic"},
                               "data", "q", "country", "language", "ai_overview", "limit")
    assert all(f"`params.{key}`" in hint for key in ("ai_overview", "country", "language", "limit"))
    assert ".q`" not in hint and ".data`" not in hint


@pytest.mark.parametrize("key", ["path_params", "pathParams"])
async def test_path_parameter_aliases_follow_the_method_and_explicit_body(key):
    read = await _refused_hint("call", {"endpoint_id": "akta.x.request-status"}, key)
    assert "Put path parameters in `params`." in read and "`query`" not in read
    write = await _refused_hint("call", {"endpoint_id": "crawl4ai.watch.budget.add"}, key)
    assert "Put path parameters in `query`." in write and "Omit `params`" not in write
    body = await _refused_hint("call", {"endpoint_id": "treg.google.serp.organic", "body": {}}, key, "q")
    assert "Put path parameters in `query`." in body and "Omit `params`" in body
    assert "`body.q`" in body and "params.q" not in body
    null_body = await _refused_hint("call", {"endpoint_id": "treg.google.serp.organic", "body": None}, key, "q")
    assert "`params.q`" in null_body and "Omit `params`" not in null_body
    unknown = await _refused_hint("call", {"endpoint_id": "missing.endpoint"}, key)
    assert "`params` for GET/HEAD/DELETE or `query` for POST/PUT/PATCH" in unknown
    assert "omit `params` when sending `body`" in unknown


async def test_call_media_redirects_only_known_non_media_endpoints():
    args = {"endpoint_id": "anyapi.youtube.search:free?tag=private-inline"}
    hint = await _refused_hint("call_media", args, "query")
    assert "Use `call` instead of `call_media` for `anyapi.youtube.search`" in hint
    assert "private-inline" not in hint and "Send the request payload" not in hint
    for endpoint in ("fishaudio.tts.s2-1-pro", "missing.endpoint"):
        hint = await _refused_hint("call_media", {"endpoint_id": endpoint}, "query")
        assert hint.endswith("Send the request payload in `body`.")
        assert "`call`" not in hint


@pytest.mark.parametrize(("tool", "accepted"), [
    ("catalog_call_read", "endpoint_id, params, idempotency_key, query, headers, authorization_method"),
    ("catalog_call_write", "endpoint_id, params, idempotency_key, query, body, headers, content_type, "
                           "form, uploads, authorization_method"),
])
async def test_directory_unknown_argument_hint_is_unchanged(tool, accepted):
    expected = (f"arguments are {accepted}. The request body goes in `body` (or `params` for a POST), "
                "the query string in `query` (or `params` for a GET)")
    assert await _refused_hint(tool, {}, "tool", path="/mcp/v2/") == expected
    args = {"endpoint_id": "anyapi.youtube.search"}
    assert await _refused_hint(tool, args, "jq", "pathParams", path="/mcp/v2/") == expected


async def _twice(clients, key: str) -> tuple[dict, dict]:
    from test_mcp_directory import _call_tool, paired_mcp_session

    async with paired_mcp_session() as session:
        first = await _call_tool(session, "call", {"endpoint_id": "edge/echo", "idempotency_key": key},
                                 clients.headers["X-Treg-Token"], path="/mcp/")
        again = await _call_tool(session, "call", {"endpoint_id": "edge/echo", "idempotency_key": key},
                                 clients.headers["X-Treg-Token"], path="/mcp/")
    return first, again


async def test_non_ascii_idempotency_key_behaves_like_an_ascii_one(clients):
    key = "promoção-検索-1"
    await _own_echo_tool(clients)
    first, again = await _twice(clients, key)
    assert first["status"] == 200 and again["status"] == 200, (first, again)
    # A header value is ASCII: the key travels percent-encoded, the same bytes every time.
    sent = first["body"]["headers"]["idempotency-key"]
    assert sent.isascii() and sent == again["body"]["headers"]["idempotency-key"]
    ascii_first, ascii_again = await _twice(clients, "retry-ascii-" + str(len(key)))
    assert ascii_first["body"]["headers"]["idempotency-key"] == "retry-ascii-" + str(len(key))
    assert again.get("replayed") == ascii_again.get("replayed")


def test_header_key_is_unchanged_when_ascii_and_distinct_when_long():
    from treg.mcp import _header_idempotency_key

    assert _header_idempotency_key("retry-1") == "retry-1"
    assert _header_idempotency_key("x" * 300) == "x" * 200
    a, b = _header_idempotency_key("é" * 100 + "a"), _header_idempotency_key("é" * 100 + "b")
    assert a != b and len(a) <= 200 and a.isascii()


async def test_directory_call_tools_refuse_unknown_arguments_too(clients):
    from test_mcp_directory import _call_tool, paired_mcp_session

    async with paired_mcp_session() as session:
        out = await _call_tool(session, "catalog_call_write",
                               {"endpoint_id": "dataforseo.google.keywords.volume",
                                "data": [{"keywords": ["coffee"]}]},
                               clients.headers["X-Treg-Token"], path="/mcp/v2/")
    assert "data" in out.get("error", ""), out
