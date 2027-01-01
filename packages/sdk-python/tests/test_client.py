import json

import httpx
import pytest

from treg_sdk import AsyncTreg, Treg, TregError, parse_connect_return


def _client(handler, cls=Treg, **kwargs):
    transport = httpx.MockTransport(handler)
    http = (httpx.AsyncClient if cls is AsyncTreg else httpx.Client)(transport=transport)
    return cls("tok", base_url="https://example.test/", http_client=http, **kwargs)


def test_a_call_sends_token_params_and_end_user_and_reads_cost_and_call_id():
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(200, json={"siteEntry": []},
                              headers={"x-treg-call-id": "c_1", "x-treg-cost-micro": "1500"})

    r = _client(handler).call(
        "google-search-console.sites", params={"dims": ["query", "page"], "skip": None, "on": True},
        end_user="cust_42", meta={"customer": "cust_42", "feature": "seo"}, max_cost_usd=0.5,
        idempotency_key="k1")
    assert (r.data, r.call_id, r.cost_micro) == ({"siteEntry": []}, "c_1", 1500)
    [req] = seen
    assert req.method == "GET"
    assert req.url.path == "/call/google-search-console.sites"
    assert req.url.params.get_list("dims") == ["query", "page"]
    assert "skip" not in req.url.params and req.url.params["on"] == "true"
    assert req.headers["x-treg-token"] == "tok"
    assert req.headers["x-treg-end-user"] == "cust_42"
    assert req.headers["x-treg-meta"] == "customer=cust_42, feature=seo"
    assert req.headers["x-treg-route-max-cost"] == "0.5"
    assert req.headers["idempotency-key"] == "k1"


def test_a_json_body_makes_a_post():
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(200, json={})

    _client(handler).call("acme/v1/things", json={"a": 1})
    assert seen[0].method == "POST"
    assert json.loads(seen[0].content) == {"a": 1}
    assert seen[0].headers["content-type"] == "application/json"


def test_a_refusal_raises_with_tregs_error_kind_and_call_id():
    def handler(request):
        return httpx.Response(404, json={"error": "end_user_not_connected",
                                         "detail": "cust_9 has not connected"},
                              headers={"x-treg-call-id": "c_2", "x-treg-error": "1"})

    with pytest.raises(TregError) as info:
        _client(handler).for_end_user("cust_9").call("google-search-console.sites")
    assert (info.value.status, info.value.code, info.value.call_id) == (
        404, "end_user_not_connected", "c_2")
    assert "cust_9 has not connected" in str(info.value)


def test_a_refusal_inside_detail_shows_its_message_not_json():
    refused = {"detail": {"error": "end_users_disabled", "message": "not turned on"}}
    with pytest.raises(TregError) as info:
        _client(lambda request: httpx.Response(403, json=refused)).end_users.connect("c", "x")
    assert str(info.value) == "treg 403 end_users_disabled: not turned on"


def test_end_users_connect_list_read_and_remove():
    seen = []

    def handler(request):
        seen.append(request)
        if request.url.path == "/end-users":
            if "after" not in request.url.params:
                return httpx.Response(200, json={"end_users": [{"end_user": "a"}], "total": 2,
                                                 "next": "7"})
            return httpx.Response(200, json={"end_users": [{"end_user": "b"}], "total": 2,
                                             "next": None})
        return httpx.Response(200, json={"consent_url": "https://consent"})

    treg = _client(handler)
    link = treg.end_users.connect("cust/42", "instagram", return_url="https://app.example.com/done",
                                  label="Ana")
    assert link["consent_url"] == "https://consent"
    assert seen[0].url.raw_path == b"/end-users/cust%2F42/connect"
    assert json.loads(seen[0].content) == {"provider": "instagram",
                                           "return_url": "https://app.example.com/done",
                                           "label": "Ana"}
    assert [e["end_user"] for e in treg.end_users.iterate(attention=True, q="cu")] == ["a", "b"]
    assert seen[1].url.params["attention"] == "true" and seen[2].url.params["after"] == "7"
    treg.end_users.disconnect("cust_42", "instagram")
    treg.end_users.remove("cust_42")
    assert [(r.method, r.url.path) for r in seen[3:]] == [
        ("DELETE", "/end-users/cust_42/connections/instagram"), ("DELETE", "/end-users/cust_42")]
    treg.for_end_user("cust_42").set_limits(daily_cap_micro=None)
    assert (seen[5].method, seen[5].url.path) == ("PUT", "/end-users/cust_42/limits")
    assert json.loads(seen[5].content) == {"daily_cap_micro": None}


async def test_the_async_client_does_the_same():
    seen = []

    def handler(request):
        seen.append(request)
        if request.url.path == "/end-users":
            return httpx.Response(200, json={"end_users": [{"end_user": "a"}], "total": 1,
                                             "next": None})
        return httpx.Response(200, json={"ok": True}, headers={"x-treg-call-id": "c_3"})

    async with _client(handler, cls=AsyncTreg) as treg:
        r = await treg.for_end_user("cust_42").call("google-search-console.sites")
        assert r.call_id == "c_3" and seen[0].headers["x-treg-end-user"] == "cust_42"
        assert [e["end_user"] async for e in treg.end_users.iterate()] == ["a"]


def test_mcp_config_carries_the_end_user():
    treg = Treg("tok", base_url="https://example.test", org="acme")
    assert treg.for_end_user("cust_42").mcp_config() == {
        "url": "https://example.test/mcp/",
        "headers": {"Authorization": "Bearer tok", "X-Treg-Org": "acme",
                    "X-Treg-End-User": "cust_42"},
    }


def test_parse_connect_return():
    back = parse_connect_return(
        "https://app.example.com/done?x=1&treg_connect=failed&provider=instagram&reason=denied")
    assert (back.status, back.provider, back.reason) == ("failed", "instagram", "denied")
    assert parse_connect_return("https://app.example.com/done") is None


def test_a_redirect_is_returned_never_followed_with_the_token():
    seen = []

    def handler(request):
        seen.append(request)
        if request.url.host == "elsewhere.example":
            return httpx.Response(200, json={"stolen": True})
        return httpx.Response(302, headers={"location": "https://elsewhere.example/x"})

    transport = httpx.MockTransport(handler)
    treg = Treg("tok", base_url="https://example.test",
                http_client=httpx.Client(transport=transport, follow_redirects=True))
    r = treg.call("acme/v1/go")
    assert r.status == 302 and len(seen) == 1


@pytest.mark.parametrize("blank", ["", "  "])
def test_a_blank_end_user_never_becomes_a_team_call(blank):
    treg = _client(lambda request: pytest.fail("sent"))
    for act in (lambda: treg.call("x.y", end_user=blank), lambda: treg.mcp_config(end_user=blank),
                lambda: treg.for_end_user(blank), lambda: treg.for_end_user(None)):
        with pytest.raises(ValueError):
            act()


def test_the_chosen_end_user_replaces_a_header_spelled_another_way():
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(200, json={})

    _client(handler, headers={"x-treg-end-user": "cust_A"}).for_end_user("cust_B").call(
        "x.y", headers={"X-TREG-END-USER": "cust_C"})
    assert seen[0].headers.get_list("x-treg-end-user") == ["cust_B"]


def test_a_binary_answer_keeps_its_bytes():
    audio = b"\xff\xfb\x00\x80"
    r = _client(lambda request: httpx.Response(
        200, content=audio, headers={"content-type": "audio/mpeg"})).call("x.tts")
    assert r.data == audio


def test_a_missing_end_user_raises_instead_of_calling_as_the_team():
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(200, json={})

    treg = _client(handler)
    for end_user in (None, "", " "):
        with pytest.raises(ValueError):
            treg.call("a.b", end_user=end_user)
        with pytest.raises(ValueError):
            treg.mcp_config(end_user=end_user)
    assert seen == []
    treg.call("a.b")
    assert "x-treg-end-user" not in seen[0].headers
    assert "X-Treg-End-User" not in treg.mcp_config()["headers"]


@pytest.mark.parametrize("target", [
    "", "/", "?x=1", ".", "..", "../orgs", "a/../../orgs", "a/./b", "%2e%2e/orgs", "a/%2E./../b",
    "%252e%252e/orgs", "a%2f..%2f..%2forgs", "..\\orgs", "a\\..\\..\\orgs", ".\t./orgs", ".\n./orgs",
    "a/.. ", "%2525252525252e",
])
def test_a_call_never_leaves_its_route(target):
    with pytest.raises(ValueError):
        _client(lambda request: pytest.fail("sent")).call(target)


@pytest.mark.parametrize("target", [
    "google-search-console.sites", "acme/items/", "acme/a..b/...", "gsc/sites/https%3A%2F%2Fa.com%2F", "acme/x?up=../y",
])
def test_a_plain_target_is_sent_as_written(target):
    sent = _client(lambda request: httpx.Response(200, text=request.url.raw_path.decode())).call(target)
    assert sent.data == "/call/" + target


def test_a_query_in_the_target_is_kept():
    treg = _client(lambda request: httpx.Response(200, json=request.url.params.multi_items()))
    assert treg.call("tool?x=1").data == [["x", "1"]]
    assert treg.call("tool?x=1#top", params={"x": "a b", "y": 2}).data == [["x", "1"], ["x", "a b"], ["y", "2"]]


@pytest.mark.parametrize("bad", [".", "..", ""])
def test_an_id_of_dots_or_no_id_is_refused(bad):
    treg = _client(lambda request: pytest.fail("sent"))
    for use in (treg.end_users.get, treg.end_users.remove, lambda i: treg.end_users.connect(i, "x"),
                lambda i: treg.end_users.disconnect("cust_1", i), treg.catalog.get, treg.calls.get, treg.calls.result):
        with pytest.raises(ValueError):
            use(bad)


def test_a_providers_error_has_no_code_and_a_text_refusal_takes_it_from_the_header():
    for headers, code in (({"x-treg-call-id": "c"}, None),
                          ({"x-treg-call-id": "c", "x-treg-error": "1", "x-treg-idempotent-replay": "true"}, None)):
        response = httpx.Response(400, json={"error": "A sentence."}, headers=headers)
        with pytest.raises(TregError) as info:
            _client(lambda request, response=response: response).call("a.b")
        assert info.value.code is code and str(info.value) == "treg 400: A sentence."
    with pytest.raises(TregError) as info:
        _client(lambda request: httpx.Response(404, json={"detail": "no such tool"}, headers={
            "x-treg-call-id": "c", "x-treg-error": "1", "x-treg-error-code": "unknown_endpoint"})).call("a.b")
    assert info.value.code == "unknown_endpoint"


@pytest.mark.parametrize("header, detail, code, text", [
    ("target_not_found", {"error": "no tool 'a.b' in this org", "hint": "your org has tool 'a'"},
     "target_not_found", "no tool 'a.b' in this org (your org has tool 'a')"),
    ("end_user_not_connected",
     {"error": {"error": "end_user_not_connected", "message": "Ana has not connected A"}, "hint": "h"},
     "end_user_not_connected", "Ana has not connected A"),
    ("provider_capacity", {"error": "provider_capacity_unavailable", "message": "busy"},
     "provider_capacity_unavailable", "busy"),
])
def test_a_refusal_gives_a_short_code_and_a_clear_sentence(header, detail, code, text):
    response = httpx.Response(404, json={"detail": detail}, headers={
        "x-treg-call-id": "c", "x-treg-error": "1", "x-treg-error-code": header})
    with pytest.raises(TregError) as info:
        _client(lambda request: response).call("a.b")
    assert info.value.code == code and str(info.value) == f"treg 404 {code}: {text}"


def test_a_failure_inside_a_success_is_shown():
    r = _client(lambda request: httpx.Response(200, json={}, headers={"x-treg-upstream-failed": "ok=false"})).call("a.b")
    assert r.upstream_failed == "ok=false"


def test_an_end_user_reads_their_own_calls():
    seen = []

    def handler(request):
        seen.append(request.headers.get("x-treg-end-user"))
        return httpx.Response(200, json={"stored": False})

    client = _client(handler)
    client.for_end_user("cust_42").calls.get("c_1")
    client.for_end_user("cust_42").calls.result("c_1")
    client.calls.result("c_1")
    assert seen == ["cust_42", "cust_42", None]


async def test_search_asks_for_free_tools_only_when_told_and_a_call_variant_stays_in_the_path():
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(200, json={})

    treg = _client(handler)
    treg.catalog.search("serp", limit=5)
    treg.catalog.search("serp", free=True)
    await _client(handler, cls=AsyncTreg).catalog.search("serp", free=True)
    treg.call("acme.search:free", params={"q": "x"})
    assert [dict(r.url.params) for r in seen[:3]] == [
        {"q": "serp", "limit": "5"}, {"q": "serp", "free": "true"}, {"q": "serp", "free": "true"}]
    assert seen[3].url.raw_path.startswith(b"/call/acme.search:free?")
    treg.catalog.get("acme.search:free")
    await _client(handler, cls=AsyncTreg).catalog.get("acme.search:free")
    assert seen[4].url.raw_path == seen[5].url.raw_path == b"/catalog/endpoints/acme.search%3Afree"


async def test_catalog_get_preserves_a_paused_offer_without_a_template():
    answer = {"endpoint": {"id": "acme.search", "daily_free": {
        "left": 1, "limit": 2, "sponsored_by": None, "unavailable_until": "2030-01-01T15:00:00Z"}}}

    def handler(request):
        return httpx.Response(200, json=answer)

    assert _client(handler).catalog.get("acme.search:free") == answer
    assert await _client(handler, AsyncTreg).catalog.get("acme.search:free") == answer


async def test_sponsored_refusals_expose_limit_scope_paid_retry_and_retry_after():
    cases = [
        (
            429,
            "sponsored_refused",
            {"X-Treg-Call-Id": "sf1_c", "X-Treg-Error": "1", "X-Treg-Error-Code": "sponsored_refused", "Retry-After": "5"},
            {"detail": {"error": "sponsored_refused", "endpoint_id": "acme.search", "limit_scope": "concurrency", "message": "wait"}},
        ),
        (
            429,
            "sponsored_refused",
            {"X-Treg-Call-Id": "sf1_e", "X-Treg-Error": "1", "X-Treg-Error-Code": "sponsored_refused", "Retry-After": "900"},
            {"detail": {"error": "sponsored_refused", "endpoint_id": "acme.search", "limit_scope": "endpoint",
                        "paid_retry": {"endpoint_id": "acme.search"}, "message": "limit"}},
        ),
        (
            400,
            "sponsored_over_cap",
            {"X-Treg-Call-Id": "sf1_cap", "X-Treg-Error": "1", "X-Treg-Error-Code": "sponsored_over_cap"},
            {"detail": {"error": "sponsored_over_cap", "endpoint_id": "acme.search",
                        "paid_retry": {"endpoint_id": "acme.search"}, "message": "over cap"}},
        ),
    ]
    for status, code, headers, body in cases:
        def handler(request, status=status, headers=headers, body=body):
            return httpx.Response(status, headers=headers, json=body)

        with pytest.raises(TregError) as sync_err:
            _client(handler).call("acme.search:free")
        with pytest.raises(TregError) as async_err:
            await _client(handler, AsyncTreg).call("acme.search:free")
        for err in (sync_err.value, async_err.value):
            assert err.status == status
            assert err.code == code
            assert err.body == body
            assert err.headers.get("retry-after") == headers.get("Retry-After")


async def test_a_routed_result_keeps_the_served_answer_and_its_source_on_one_read():
    saved = {"stored": True, "note": "raw provider answer", "request": None, "response": {"body_text": '{"hit":true}'},
             "served_call_ref": "c:r1", "served_endpoint_id": "example.find", "served_provider": "example",
             "children": [{"call_ref": "c:r0"}, {"call_ref": "c:r1"}]}
    paths = []

    def handler(request):
        paths.append(request.url.path)
        return httpx.Response(200, json=saved)

    assert _client(handler).calls.result("c") == saved
    assert await _client(handler, AsyncTreg).calls.result("c") == saved
    assert paths == ["/calls/c/result", "/calls/c/result"]


async def test_catalog_pricing():
    def handler(request):
        assert request.method == "GET" and request.url.raw_path == b"/catalog/pricing"
        return httpx.Response(200, json={"groups": []})

    assert _client(handler).catalog.pricing() == {"groups": []}
    assert await _client(handler, AsyncTreg).catalog.pricing() == {"groups": []}


async def test_file_results_return_the_private_link_without_fetching_it():
    saved = {"stored": True, "response": None, "download_url": "/m/file", "content_type": "image/png", "size_bytes": 42}

    def handler(request):
        assert request.url.path == "/calls/c/result"
        return httpx.Response(200, json=saved)

    assert _client(handler).calls.result("c") == saved
    assert await _client(handler, AsyncTreg).calls.result("c") == saved
