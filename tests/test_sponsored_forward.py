"""The main service's half of a sponsored call: `/call/<endpoint_id>:free` (or `%3Afree`) goes to
the sponsored service before any authentication, team or money read, with the variant stripped and
the client's address and ASN as the main service resolves them. The answer comes back as sent.
Every other `/call/` request takes the path it always took.
"""
from __future__ import annotations

import asyncio
import gzip
import json

import httpx
import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy.exc import TimeoutError as PoolTimeoutError
from sqlmodel import select

from treg import audit, call_variant, mcp_calls, policy
from treg.api import app as registry_app
from treg.bootstrap_sponsored import create_sponsored_app
from treg.config import Settings, get_settings
from treg.infra.db import session_maker
from treg.models import CallRecord
from treg.application.call import service as call_service, sponsored as sponsored_call
from treg.application.call.types import ClientInfo, Origin
from treg.domain.catalog import store
from treg.routers import sponsored_forward
from treg.routers.sponsored import CLIENT_ASN_HEADER, CLIENT_IP_HEADER, FORWARD_HEADER

from test_sponsored_call import (  # noqa: F401 - fixture reuse
    EP, EP_MICRO, FORWARD_TOKEN, QUERY, SPONSORED_ID, _org_id, _statements, forwarding, platform_on, sponsor,
)

FORWARD_URL = "http://sponsored.internal"
EDGE_ASN = "x-edge-asn"
NOT_OFFERED = ("This deployment does not offer sponsored calls. Call the endpoint without :free to pay "
               "its normal price.")
UNAVAILABLE = "Sponsored calls are unavailable right now. Call the endpoint without :free to pay its normal price."
MISCONFIGURED = ("Sponsored calls are unavailable: this deployment's forward to its sponsored service is "
                 "misconfigured. Call the endpoint without :free to pay its normal price.")


class _Target:
    """A stand-in for the sponsored service: records each request as it arrived, answers `answer`."""

    def __init__(self) -> None:
        self.seen: list[dict] = []
        self.answer: tuple[int, list[tuple[bytes, bytes]], bytes] = (200, [(b"content-type", b"application/json")], b"{}")

    async def __call__(self, scope, receive, send) -> None:
        body = b""
        while True:
            message = await receive()
            body += message.get("body", b"")
            if not message.get("more_body"):
                break
        self.seen.append({"method": scope["method"], "path": scope["raw_path"], "query": scope["query_string"],
                          "headers": scope["headers"], "body": body})
        status, headers, content = self.answer
        await send({"type": "http.response.start", "status": status, "headers": headers})
        await send({"type": "http.response.body", "body": content})

    def header(self, request: dict, name: str) -> list[str]:
        return [v.decode() for k, v in request["headers"] if k.decode().lower() == name.lower()]


def _forward_to(monkeypatch, transport: httpx.AsyncBaseTransport) -> None:
    monkeypatch.setenv("TREG_SPONSORED_FORWARD_URL", FORWARD_URL)
    monkeypatch.setenv("TREG_CLIENT_ASN_HEADER", EDGE_ASN)
    get_settings.cache_clear()
    monkeypatch.setattr(registry_app.state, "sponsored_forward",
                        AsyncClient(transport=transport, timeout=httpx.Timeout(5.0)), raising=False)


@pytest.fixture
def target(clients, forwarding, sponsor, monkeypatch):
    t = _Target()
    _forward_to(monkeypatch, ASGITransport(app=t))
    yield t
    get_settings.cache_clear()


@pytest.fixture
def sponsored_service(clients, forwarding, monkeypatch):
    """The real sponsored service behind the main one. Created before `sponsor`, whose registry
    replaces the one it loads."""
    app = create_sponsored_app()
    app.state.http = registry_app.state.http
    _forward_to(monkeypatch, ASGITransport(app=app))
    yield app
    get_settings.cache_clear()


async def _no_call_record() -> None:
    await audit.drain()
    async with session_maker() as db:
        assert (await db.execute(select(CallRecord))).first() is None


# ---- through to the sponsored service ------------------------------------------------------------

@pytest.mark.parametrize("variant", [":free", "%3Afree", "%3afree"])
async def test_a_variant_call_is_served_by_the_sponsored_service(
        clients, sponsored_service, platform_on, sponsor, variant):
    r = await clients.get(f"/call/{EP}{variant}", params=QUERY,
                          headers={"X-Forwarded-For": "203.0.113.50", EDGE_ASN: "64501"})
    assert r.status_code == 200, r.text
    assert r.headers["X-Treg-Cost-Micro"] == "0" and SPONSORED_ID.match(r.headers["X-Treg-Call-Id"])
    assert call_variant.SPONSORED_OUTCOME not in r.headers
    [ctx] = sponsor["asked"]
    assert (ctx.endpoint_id, ctx.funding, ctx.client_ip, ctx.client_asn) == (EP, "sponsored", "203.0.113.50", "64501")
    await _no_call_record()


async def test_a_refusal_of_the_sponsored_service_comes_back_as_it_sent_it(
        clients, sponsored_service, platform_on, sponsor):
    sponsor["answer"] = policy.SponsorRefusal(429, "used up for this hour", retry_after_s=120)
    r = await clients.get(f"/call/{EP}:free", params=QUERY)
    assert r.status_code == 429
    assert r.json()["detail"] == {"error": "sponsored_refused", "endpoint_id": EP, "message": "used up for this hour"}
    assert (r.headers["Retry-After"], r.headers["X-Treg-Error-Code"], r.headers["X-Treg-Error"]) == (
        "120", "sponsored_refused", "1")
    assert SPONSORED_ID.match(r.headers["X-Treg-Call-Id"])
    await _no_call_record()


# ---- what is forwarded ---------------------------------------------------------------------------

async def test_the_forward_carries_the_request_and_the_main_services_view_of_the_client(clients, target):
    body = json.dumps({"q": "a:b", "n": [1, 2]}).encode()
    r = await clients.post(
        f"/call/{EP}%3Afree?tag=a&tag=b&q=a%3Ab%20c", content=body,
        headers={"Content-Type": "application/json", "X-Custom": "kept", "X-Forwarded-For": "203.0.113.50",
                 EDGE_ASN: "64501", FORWARD_HEADER: "client-chosen", CLIENT_IP_HEADER: "198.51.100.7",
                 CLIENT_ASN_HEADER: "13335"})
    assert r.status_code == 200, r.text
    [seen] = target.seen
    assert (seen["method"], seen["path"], seen["query"], seen["body"]) == (
        "POST", f"/call/{EP}".encode(), b"tag=a&tag=b&q=a%3Ab%20c", body)
    assert target.header(seen, FORWARD_HEADER) == [FORWARD_TOKEN]
    assert target.header(seen, CLIENT_IP_HEADER) == ["203.0.113.50"]
    assert target.header(seen, CLIENT_ASN_HEADER) == ["64501"]
    assert target.header(seen, "X-Treg-Token") == [clients.headers["X-Treg-Token"]]
    assert target.header(seen, "X-Custom") == ["kept"]
    assert target.header(seen, "Content-Type") == ["application/json"]


@pytest.mark.parametrize("asn", ["", "AS64501", "64501, 1"])
async def test_an_asn_the_edge_did_not_give_as_digits_is_sent_as_unknown(clients, target, asn):
    r = await clients.get(f"/call/{EP}:free", headers={EDGE_ASN: asn})
    assert r.status_code == 200, r.text
    assert target.header(target.seen[0], CLIENT_ASN_HEADER) == [""]


async def test_the_answer_comes_back_unchanged(clients, target):
    content = gzip.compress(b'{"detail": "refused by the sponsor"}')
    target.answer = (429, [(b"content-type", b"application/json"), (b"content-encoding", b"gzip"),
                           (b"content-length", str(len(content)).encode()), (b"x-treg-call-id", b"sf1_" + b"a" * 32),
                           (b"x-treg-cost-micro", b"0"), (b"x-treg-error", b"1"),
                           (b"x-treg-error-code", b"sponsored_refused"), (b"retry-after", b"77"),
                           (b"x-vendor", b"one"), (b"x-vendor", b"two")], content)
    async with clients.stream("GET", f"/call/{EP}:free") as r:
        raw = b"".join([chunk async for chunk in r.aiter_raw()])
    assert r.status_code == 429 and raw == content
    for name, value in target.answer[1]:
        assert value.decode() in r.headers.get_list(name.decode()), name
    assert r.headers.get_list("x-vendor") == ["one", "two"]


async def test_a_forwarded_call_reads_nothing_on_the_main_service(clients, target):
    with _statements() as reads:
        r = await clients.get(f"/call/{EP}:free", params=QUERY)
    assert r.status_code == 200, r.text
    assert reads == []


async def _raw_get(app, path: bytes, query: bytes, token: str) -> tuple[int, dict]:
    """A GET with these exact bytes in its path and query, as an ASGI server hands them on."""
    from urllib.parse import unquote_to_bytes
    scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "GET",
             "scheme": "http", "path": unquote_to_bytes(path).decode("utf-8", "replace"), "raw_path": path,
             "query_string": query, "root_path": "", "client": ("203.0.113.60", 1), "server": ("test", 80),
             "headers": [(b"host", b"test"), (b"x-treg-token", token.encode())]}
    sent: list[dict] = []
    asked, done = [], asyncio.Event()

    async def receive():
        asked.append(1)
        if len(asked) == 1:
            return {"type": "http.request", "body": b"", "more_body": False}
        await done.wait()
        return {"type": "http.disconnect"}

    async def send(message):
        sent.append(message)
        if message["type"] == "http.response.body" and not message.get("more_body"):
            done.set()
    await app(scope, receive, send)
    body = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
    return sent[0]["status"], json.loads(body)


async def test_the_forward_leaves_the_edges_own_address_and_asn_headers_behind(clients, target, monkeypatch):
    monkeypatch.setenv("TREG_CLIENT_IP_HEADER", "Fly-Client-Ip")
    get_settings.cache_clear()
    r = await clients.get(f"/call/{EP}:free", params=QUERY,
                          headers={"fly-client-ip": "203.0.113.50", "X-Edge-ASN": "64501"})
    assert r.status_code == 200, r.text
    [seen] = target.seen
    assert target.header(seen, "fly-client-ip") == [] and target.header(seen, EDGE_ASN) == []
    assert target.header(seen, CLIENT_IP_HEADER) == ["203.0.113.50"]
    assert target.header(seen, CLIENT_ASN_HEADER) == ["64501"]


@pytest.mark.parametrize("spell", [str, str.lower, str.upper])
async def test_the_edges_address_and_asn_headers_reach_no_vendor_on_a_paid_or_free_call(
        clients, sponsored_service, platform_on, sponsor, monkeypatch, spell):
    monkeypatch.setenv("TREG_CLIENT_IP_HEADER", "X-Edge-Ip")
    get_settings.cache_clear()
    edge = {spell("X-Edge-Ip"): "203.0.113.50", spell("X-Edge-Asn"): "64501"}
    paid = await clients.get(f"/call/{EP}", params=QUERY, headers=edge)
    free = await clients.get(f"/call/{EP}:free", params=QUERY, headers=edge)
    for r in (paid, free):
        assert r.status_code == 200, r.text
        seen = r.json()["headers"]
        assert "x-edge-ip" not in seen and "x-edge-asn" not in seen, seen
        assert "64501" not in json.dumps(seen)
    assert SPONSORED_ID.match(free.headers["X-Treg-Call-Id"]) and not SPONSORED_ID.match(paid.headers["X-Treg-Call-Id"])


@pytest.mark.parametrize("query", [
    b"engine=google&q=caf%C3%A9%20cr%C3%A8me",
    b"engine=google&q=a+b%2Bc%26d%3De&x=1",
])
async def test_the_upstream_sees_the_query_a_paid_call_sends(
        clients, sponsored_service, platform_on, sponsor, query):
    token = clients.headers["X-Treg-Token"]
    paid_status, paid = await _raw_get(registry_app, f"/call/{EP}".encode(), query, token)
    free_status, free = await _raw_get(registry_app, f"/call/{EP}:free".encode(), query, token)
    assert (paid_status, free_status) == (200, 200), (paid, free)
    assert free["raw_query"] == paid["raw_query"] and free["query_multi"] == paid["query_multi"]
    assert len(sponsor["asked"]) == 1


async def test_raw_utf8_in_the_query_reaches_the_sponsored_service_as_the_same_octets(
        clients, sponsored_service, platform_on, sponsor):
    from urllib.parse import unquote_to_bytes
    raw = "engine=google&q=caf\u00e9-cr\u00e8me&t=\u6771\u4eac".encode()
    status, free = await _raw_get(registry_app, f"/call/{EP}:free".encode(), raw, clients.headers["X-Treg-Token"])
    assert status == 200, free
    assert unquote_to_bytes(free["raw_query"].removesuffix("&api_key=PLATFORM-SERPAPI-KEY")) == raw
    assert ["q", "caf\u00e9-cr\u00e8me"] in free["query_multi"] and ["t", "\u6771\u4eac"] in free["query_multi"]


async def test_raw_utf8_in_the_path_is_forwarded_as_the_same_octets(clients, target):
    from urllib.parse import unquote_to_bytes
    status, _ = await _raw_get(registry_app, "/call/caf\u00e9.x:free".encode(), b"", clients.headers["X-Treg-Token"])
    assert status == 200
    assert unquote_to_bytes(target.seen[0]["path"]) == "/call/caf\u00e9.x".encode()


# ---- refusals the main service gives itself ------------------------------------------------------

@pytest.mark.parametrize("rest", [f"{EP}:fast", f"{EP}:FREE", f"{EP}:free:free", f"{EP}%3Afree%3afree",
                                  f"{EP}:", f"{EP}:%66ree"])
async def test_an_unknown_or_second_variant_is_a_400_that_names_the_supported_ones(clients, target, rest):
    with _statements() as reads:
        r = await clients.get(f"/call/{rest}")
    assert r.status_code == 400, r.text
    detail = r.json()["detail"]
    assert detail["error"] == "unknown_call_variant" and detail["endpoint_id"] == rest
    assert detail["message"].endswith("written <endpoint_id>:<variant>, where <variant> is one of: "
                                      "free, pro, flash.")
    assert (r.headers["X-Treg-Error"], r.headers["X-Treg-Error-Code"]) == ("1", "unknown_call_variant")
    assert target.seen == [] and reads == []


# ---- route variants stay on the paid path --------------------------------------------------------

async def _through(rest: bytes, headers: list[tuple[bytes, bytes]] = ()) -> tuple[list[dict], int | None]:
    """What the app behind the middleware saw for `GET /call/<rest>?a=1`, and the refusal status."""
    inner, sent = _Target(), []
    scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "GET",
             "path": "/call/" + rest.decode(), "raw_path": b"/call/" + rest, "query_string": b"a=1",
             "headers": list(headers), "app": registry_app}

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        sent.append(message)
    await sponsored_forward.SponsoredForwardMiddleware(inner)(scope, receive, send)
    status = next((m["status"] for m in sent if m["type"] == "http.response.start"), None)
    return inner.seen, None if inner.seen else status


@pytest.mark.parametrize("variant", call_variant.ROUTE_VARIANTS)
@pytest.mark.parametrize("sep", [b":", b"%3A", b"%3a"])
async def test_a_route_variant_reaches_the_paid_route_as_the_route_header(variant, sep):
    [seen], _ = await _through(EP.encode() + sep + variant.encode(), [(b"x-treg-route", variant.encode())])
    assert (seen["path"], seen["query"]) == (f"/call/{EP}".encode(), b"a=1")
    assert [v for k, v in seen["headers"] if k == b"x-treg-route"] == [variant.encode()]


async def test_a_route_variant_and_a_different_route_header_are_a_400():
    seen, status = await _through(f"{EP}:pro".encode(), [(b"X-Treg-Route", b"free")])
    assert seen == [] and status == 400


async def test_a_route_variant_is_the_paid_call_over_http(clients, target, platform_on, sponsor):
    r = await clients.get(f"/call/{EP}:pro", params=QUERY)
    assert r.status_code == 200, r.text
    assert not SPONSORED_ID.match(r.headers["X-Treg-Call-Id"])
    assert target.seen == [] and sponsor["asked"] == []


async def test_one_idempotency_key_replays_only_the_same_route_variant(clients, target, platform_on, sponsor):
    key = {"Idempotency-Key": "variant-replay-1"}
    first = await clients.get(f"/call/{EP}:pro", params=QUERY, headers=key)
    assert first.status_code == 200, first.text
    again = await clients.get(f"/call/{EP}", params=QUERY, headers={**key, "X-Treg-Route": "Pro"})
    assert again.status_code == 200 and again.headers["X-Treg-Call-Id"] == first.headers["X-Treg-Call-Id"]
    plain = await clients.get(f"/call/{EP}", params=QUERY, headers=key)
    assert plain.status_code == 422, plain.text


async def test_an_mcp_route_variant_is_the_paid_call(clients, target, platform_on, sponsor):
    out = await _mcp_call(clients, {"endpoint_id": f"{EP}:pro", "params": QUERY})
    assert out["status"] == 200 and not SPONSORED_ID.match(out["call_id"])
    assert target.seen == [] and sponsor["asked"] == []


async def test_an_mcp_route_variant_and_a_different_route_header_are_refused(clients, target):
    out = await _mcp_call(clients, {"endpoint_id": f"{EP}:pro", "params": QUERY,
                                    "headers": {"x-treg-route": "free"}})
    assert "send one" in out["error"] and target.seen == []


async def test_without_a_forward_url_the_deployment_offers_no_sponsored_calls(clients, forwarding, monkeypatch):
    monkeypatch.delenv("TREG_SPONSORED_FORWARD_URL", raising=False)
    get_settings.cache_clear()
    with _statements() as reads:
        r = await clients.get(f"/call/{EP}:free", params=QUERY)
    assert r.status_code == 400, r.text
    assert r.json()["detail"] == {"error": "sponsored_not_offered", "endpoint_id": EP, "message": NOT_OFFERED}
    assert r.headers["X-Treg-Error-Code"] == "sponsored_not_offered" and reads == []
    await _no_call_record()


async def test_a_forward_url_on_a_deployment_with_no_sponsor_offers_no_sponsored_calls(clients, target, monkeypatch):
    monkeypatch.setattr(policy, "registry", policy.PolicyRegistry())
    r = await clients.get(f"/call/{EP}:free", params=QUERY)
    assert r.status_code == 400, r.text
    assert r.json()["detail"] == {"error": "sponsored_not_offered", "endpoint_id": EP, "message": NOT_OFFERED}
    assert target.seen == []


# ---- whether the forward works, before any endpoint is sponsored ---------------------------------

@pytest.fixture
def no_pools(monkeypatch):
    """A sponsor that opens no endpoint yet, as a rollout's first step deploys it."""
    async def admission(ctx):
        raise AssertionError("nothing is sponsored")

    async def finish(ctx, grant, outcome):
        raise AssertionError("nothing was granted")

    async def balance(ctx):
        return {}

    registry = policy.PolicyRegistry()
    registry.on_sponsor(pools=[], admission=admission, finish=finish, balance=balance)
    monkeypatch.setattr(policy, "registry", registry)


def _with_secret(app, secret: str):
    """`app` behind a main service that forwards with `secret`."""
    name = FORWARD_HEADER.lower().encode()

    async def asgi(scope, receive, send):
        headers = [(k, secret.encode() if k.lower() == name else v) for k, v in scope["headers"]]
        await app({**scope, "headers": headers}, receive, send)
    return asgi


async def test_with_no_pool_yet_free_is_answered_by_the_sponsored_service_with_its_call_id(
        clients, sponsored_service, platform_on, no_pools):
    r = await clients.get(f"/call/{EP}:free", params=QUERY)
    assert r.status_code == 400, r.text
    assert r.json()["detail"]["error"] == r.headers["X-Treg-Error-Code"] == "sponsored_not_offered"
    assert SPONSORED_ID.match(r.headers["X-Treg-Call-Id"])
    await _no_call_record()


async def test_an_endpoint_closed_at_startup_is_answered_by_the_sponsored_service_as_not_offered(
        clients, sponsored_service, platform_on, sponsor):
    policy.registry.close_sponsored_endpoints([EP])
    r = await clients.get(f"/call/{EP}:free", params=QUERY)
    assert r.status_code == 400, r.text
    assert r.json()["detail"]["error"] == r.headers["X-Treg-Error-Code"] == "sponsored_not_offered"
    assert SPONSORED_ID.match(r.headers["X-Treg-Call-Id"]) and sponsor["asked"] == []
    await _no_call_record()


async def test_a_forward_the_sponsored_service_refuses_is_a_503_naming_a_misconfigured_forward(
        clients, sponsored_service, platform_on, sponsor, monkeypatch, caplog):
    _forward_to(monkeypatch, ASGITransport(app=_with_secret(sponsored_service, "not-the-secret")))
    r = await clients.get(f"/call/{EP}:free", params=QUERY)
    assert r.status_code == 503, r.text
    assert r.json()["detail"] == {"error": "sponsored_misconfigured", "endpoint_id": EP, "message": MISCONFIGURED}
    assert (r.headers["X-Treg-Error"], r.headers["X-Treg-Error-Code"]) == ("1", "sponsored_misconfigured")
    assert "X-Treg-Call-Id" not in r.headers and sponsor["asked"] == []
    assert "event=sponsored_forward_misconfigured" in caplog.text
    await _no_call_record()


async def test_a_forward_url_that_points_at_the_main_service_is_refused_without_a_loop_or_a_paid_call(
        clients, forwarding, platform_on, sponsor, monkeypatch):
    hops: list[str] = []

    async def main_again(scope, receive, send):
        hops.append(scope["path"])
        await registry_app(scope, receive, send)
    _forward_to(monkeypatch, ASGITransport(app=main_again))
    r = await clients.get(f"/call/{EP}:free", params=QUERY)
    assert r.status_code == 503, r.text
    assert r.json()["detail"] == {"error": "sponsored_misconfigured", "endpoint_id": EP, "message": MISCONFIGURED}
    assert hops == [f"/call/{EP}"] and sponsor["asked"] == []
    await _no_call_record()


@pytest.mark.parametrize("rest", [EP, f"{EP}:free"])
async def test_the_main_service_refuses_a_call_that_carries_the_forward_secret(
        clients, forwarding, platform_on, sponsor, rest):
    """Only the main service sends the secret, so a request that carries it was forwarded to a
    main service: never served here, paid or forwarded again."""
    with _statements() as reads:
        r = await clients.get(f"/call/{rest}", params=QUERY, headers={FORWARD_HEADER: FORWARD_TOKEN})
    assert r.status_code == 403, r.text
    assert r.json()["detail"]["error"] == r.headers["X-Treg-Error-Code"] == "sponsored_misconfigured"
    assert reads == [] and sponsor["asked"] == []
    await _no_call_record()


@pytest.mark.parametrize("failure", [httpx.ConnectError("refused"), httpx.ConnectTimeout("slow"),
                                     httpx.PoolTimeout("busy")])
async def test_a_sponsored_service_that_cannot_be_reached_is_a_503_that_offers_the_paid_call(
        clients, forwarding, sponsor, monkeypatch, failure):
    """Nothing reached it, so nothing ran: paying for the call instead is safe."""
    def fail(request: httpx.Request) -> httpx.Response:
        raise failure
    _forward_to(monkeypatch, httpx.MockTransport(fail))
    r = await clients.get(f"/call/{EP}:free", params=QUERY)
    assert r.status_code == 503, r.text
    assert r.json()["detail"] == {"error": "sponsored_unavailable", "endpoint_id": EP, "message": UNAVAILABLE}
    assert (r.headers["X-Treg-Error"], r.headers["X-Treg-Error-Code"]) == ("1", "sponsored_unavailable")
    assert r.headers["Retry-After"] == "5"
    await _no_call_record()


@pytest.mark.parametrize("failure", [httpx.ReadTimeout("slow"), httpx.RemoteProtocolError("closed"),
                                     httpx.ReadError("reset"), httpx.WriteError("reset"),
                                     httpx.WriteTimeout("slow")])
async def test_a_forward_that_fails_once_sent_is_a_503_that_never_offers_the_paid_call(
        clients, forwarding, sponsor, monkeypatch, failure):
    """The sponsored call may still be running, and counted: paying for it again would pay twice."""
    def fail(request: httpx.Request) -> httpx.Response:
        raise failure
    _forward_to(monkeypatch, httpx.MockTransport(fail))
    r = await clients.get(f"/call/{EP}:free", params=QUERY)
    assert r.status_code == 503, r.text
    detail = r.json()["detail"]
    assert (detail["error"], detail["endpoint_id"]) == ("sponsored_interrupted", EP)
    assert ":free" not in detail["message"] and "price" not in detail["message"]
    assert "may still" in detail["message"]
    assert (r.headers["X-Treg-Error"], r.headers["X-Treg-Error-Code"]) == ("1", "sponsored_interrupted")
    assert r.headers["Retry-After"] == "5"
    await _no_call_record()


async def test_a_server_error_the_sponsored_service_sent_outside_a_call_is_an_interrupted_call(clients, target):
    """A call its server cancelled (a deploy's graceful timeout) or a crash is answered by the server
    itself, a bare 500 with no call id: the call may have run, as when the connection drops."""
    target.answer = (500, [(b"content-type", b"text/plain; charset=utf-8")], b"Internal Server Error")
    r = await clients.get(f"/call/{EP}:free", params=QUERY)
    assert r.status_code == 503, r.text
    assert r.json()["detail"]["error"] == r.headers["X-Treg-Error-Code"] == "sponsored_interrupted"
    assert r.headers["Retry-After"] == "5"
    await _no_call_record()


async def test_a_server_error_of_the_call_itself_comes_back_as_it_was_sent(clients, target):
    target.answer = (502, [(b"content-type", b"application/json"), (b"x-treg-call-id", b"sf1_" + b"b" * 32)],
                     b'{"detail": "upstream failed"}')
    r = await clients.get(f"/call/{EP}:free", params=QUERY)
    assert (r.status_code, r.json(), r.headers["X-Treg-Call-Id"]) == (502, {"detail": "upstream failed"}, "sf1_" + "b" * 32)


@pytest.mark.parametrize("call_timeout_s", ["30", "180"])
def test_the_forward_outlasts_the_sponsored_calls_deadline(monkeypatch, call_timeout_s):
    """Both come from TREG_CALL_TIMEOUT_S, so the sponsored service always answers first, with room
    for its caller read and the grant's finish."""
    monkeypatch.setenv("TREG_CALL_TIMEOUT_S", call_timeout_s)
    get_settings.cache_clear()
    try:
        timeout = sponsored_forward.client().timeout
        deadline = sponsored_call.deadline_s()
    finally:
        get_settings.cache_clear()
    assert int(call_timeout_s) < deadline and deadline + 5 <= timeout.read
    assert timeout.connect <= 5 and timeout.pool <= 5


def test_a_forward_url_needs_the_forward_secret():
    with pytest.raises(ValueError, match="needs TREG_SPONSORED_FORWARD_TOKEN"):
        Settings(sponsored_forward_url=FORWARD_URL, sponsored_forward_token="")
    with pytest.raises(ValueError, match="http"):
        Settings(sponsored_forward_url="sponsored.internal", sponsored_forward_token="x")


# ---- everything else takes the paid path -----------------------------------------------------------

@pytest.mark.parametrize("rest", [
    "gemini/v1beta/models/gemini-2.5-flash:generateContent",
    "https://api.example.com/v1/a:free",
    "https:/api.example.com/v1:free",
    "https%3A%2F%2Fapi.example.com%2Fv1%3Afree",
    "mytool%2Fitems:free",
    ":free",
    "..:free",
])
async def test_a_colon_outside_an_endpoint_id_is_left_to_the_paid_path(clients, target, rest):
    r = await clients.get(f"/call/{rest}")
    assert target.seen == []
    assert r.status_code == 404 and r.json()["detail"].startswith("no ")
    assert len(r.headers["X-Treg-Call-Id"]) == 32


@pytest.mark.parametrize("path", [
    f"/%63all/{EP}:free",
    f"/%63all/{EP}%3afree",
    f"/call%2F{EP}:free",
    f"/call%2f{EP}%3Afree",
    f"/%63all/x/call/{EP}:free",
    f"/c%61ll/{EP}:fast",
])
async def test_an_encoded_call_prefix_that_could_carry_a_variant_is_a_400(clients, target, path):
    """The variant is read on the raw path, after a literal `/call/`; one spelled any other way
    would otherwise reach the paid route as `<endpoint_id>:free`."""
    with _statements() as reads:
        r = await clients.get(path, params=QUERY)
    assert r.status_code == 400, r.text
    assert r.json()["detail"]["error"] == r.headers["X-Treg-Error-Code"] == "unrecognized_call_path"
    assert "/call/" in r.json()["detail"]["message"]
    assert target.seen == [] and reads == []
    await _no_call_record()


@pytest.mark.parametrize("path", [
    f"/%63all/{EP}",
    f"/call/{EP}?q=a%3Ab",
    f"/call%2F{EP}",
])
async def test_an_encoded_character_with_no_variant_is_the_paid_call(clients, target, platform_on, sponsor, path):
    r = await clients.get(path, params=QUERY)
    assert r.status_code == 200, r.text
    assert r.headers["X-Treg-Cost-Micro"] == str(EP_MICRO) and target.seen == []


async def test_a_paid_call_is_unchanged_whatever_internal_headers_it_carries(
        clients, target, forwarding, platform_on, sponsor):
    r = await clients.get(f"/call/{EP}", params=QUERY,
                          headers={**forwarding, FORWARD_HEADER: "client-chosen", "X-Treg-Free": "1"})
    assert r.status_code == 200, r.text
    assert r.headers["X-Treg-Cost-Micro"] == str(EP_MICRO) and not SPONSORED_ID.match(r.headers["X-Treg-Call-Id"])
    assert target.seen == [] and sponsor["asked"] == []
    await audit.drain()
    async with session_maker() as db:
        assert (await db.execute(select(CallRecord))).first() is not None


# ---- MCP ---------------------------------------------------------------------------------------------

@pytest.mark.parametrize("value", [None, "", "u-1"])
def test_forward_round_trips_blank_call_headers(value):
    from treg.application.call.types import CallOptions, ClientInfo
    from treg.routers.call_request import headers_of, split

    client = ClientInfo(hints=value)
    options = CallOptions(end_user=value, route=(("x-treg-route-prefer", ""), ("x-treg-route-prefer", "next")))
    assert split(headers_of(client, options)) == ((), client, options)


async def _mcp_call(clients, args: dict, headers: dict | None = None) -> dict:
    from test_mcp import _call_tool, mcp_session

    token = clients.headers["X-Treg-Token"]
    async with mcp_session(clients) as c:
        c.headers.update(headers or {})
        return await _call_tool(c, "call", args, token=token)


async def test_mcp_call_takes_the_variant_through_the_same_forward(clients, sponsored_service, platform_on, sponsor):
    out = await _mcp_call(clients, {"endpoint_id": f"{EP}:free", "params": QUERY},
                          headers={"X-Forwarded-For": "203.0.113.51", EDGE_ASN: "64502"})
    assert out["status"] == 200, out
    assert SPONSORED_ID.match(out["call_id"]) and out["endpoint_id"] == EP
    [ctx] = sponsor["asked"]
    assert (ctx.endpoint_id, ctx.client_ip, ctx.client_asn) == (EP, "203.0.113.51", "64502")
    await _no_call_record()


@pytest.mark.parametrize("retry", [5, 30, 31, 3600, None])
async def test_mcp_sponsored_refusal_distinguishes_short_waits_from_shared_resets(
        clients, sponsored_service, platform_on, sponsor, retry):
    sponsor["answer"] = policy.SponsorRefusal(429, "Please wait.", retry_after_s=retry, reason="private_label")
    out = await _mcp_call(clients, {"endpoint_id": f"{EP}:free", "params": QUERY})
    assert out["status"] == 429 and out["body"]["detail"]["error"] == "sponsored_refused"
    assert out.get("retry_after") == (str(retry) if retry is not None else None)
    assert "private_label" not in json.dumps(out) and "suggestion" not in out
    hint = out["hint"]
    if retry is not None and retry <= 30:
        assert f"Wait {retry} seconds" in hint and "reset" not in hint and "paid" not in hint
    else:
        assert "Do not retry :free or switch to another :free endpoint before reset" in hint
        assert "shared across endpoints" in hint and "user allows paid spend" in hint
        assert "without :free at its listed price" in hint


async def test_mcp_does_not_advise_on_a_replayed_sponsored_refusal(clients, target):
    target.answer = (429, [(b"x-treg-error-code", b"sponsored_refused"), (b"x-treg-error", b"1"),
                           (b"x-treg-idempotent-replay", b"true"), (b"retry-after", b"300")], b"{}")
    out = await _mcp_call(clients, {"endpoint_id": f"{EP}:free", "params": QUERY})
    assert out["replayed"] and out["retry_after"] == "300" and "stored answer" in out["hint"]


async def test_mcp_parameter_recovery_stays_sponsored(clients, sponsored_service, platform_on, sponsor, posthog_events):
    out = await _mcp_call(clients, {"endpoint_id": f"{EP}:free", "params": {"engine": "google"}})
    assert out["status"] == 400 and out["whose_error"] == "treg"
    assert json.loads(out["call_template"])["endpoint_id"] == f"{EP}:free"
    [event] = await posthog_events()
    props = event["properties"]
    assert props["failure_kind"] == "catalog_parameter_invalid"
    assert props["funding"] == "sponsored" and props["endpoint_id"] == EP
    assert props["call_ref"] == out["call_id"] and not sponsor["asked"]
    assert not await posthog_events("mcp_call_refused")


@pytest.mark.parametrize("during_lookup", [True, False])
async def test_forwarded_pool_saturation_belongs_to_treg(
        clients, sponsored_service, platform_on, sponsor, monkeypatch, during_lookup):
    async def busy(*args, **kwargs):
        raise PoolTimeoutError("pool unavailable")

    if during_lookup:
        monkeypatch.setattr(sponsored_service.state.sponsored_callers, "get", busy)
    else:
        monkeypatch.setattr(call_service, "resolve_marketplace_target", busy)
    response = await clients.get(f"/call/{EP}:free", params=QUERY)
    assert response.status_code == 503 and call_variant.SPONSORED_OUTCOME not in response.headers
    assert "X-Treg-Error" not in response.headers
    if not during_lookup:
        plain = await clients.get(f"/call/{EP}", params=QUERY)
        assert plain.status_code == 503 and call_variant.SPONSORED_OUTCOME not in plain.headers
    out = await _mcp_call(clients, {"endpoint_id": f"{EP}:free", "params": QUERY})
    assert out["status"] == 503 and out["whose_error"] == "treg" and out["retry_after"]
    assert out["body"]["treg_saturated"] and "suggestion" not in out


@pytest.mark.parametrize("status", [424, 429, 503])
async def test_sponsored_provider_failure_suggests_alternatives_despite_spoofed_saturation(
        clients, sponsored_service, platform_on, sponsor, monkeypatch, posthog_events, status):
    settings = get_settings()
    monkeypatch.setattr(settings, "platform_providers", "serpapi,crawl4ai")
    monkeypatch.setattr(settings, "platform_key_crawl4ai", "test-key")

    def upstream(request):
        return httpx.Response(status, headers={"X-Treg-Sponsored-Outcome": "db_pool",
                                              "content-type": "application/json"},
                              stream=httpx.ByteStream(b'{"treg_saturated":true}'))

    async with AsyncClient(transport=httpx.MockTransport(upstream)) as http:
        monkeypatch.setattr(sponsored_service.state, "http", http)
        out = await _mcp_call(clients, {"endpoint_id": f"{EP}:free", "params": QUERY})
    assert out["status"] == status and out["whose_error"] == "provider" and out["body"]["treg_saturated"]
    assert "nothing was charged" in out["suggestion"] and "crawl4ai.google.serp.organic" in out["suggestion"]
    [event] = await posthog_events()
    assert event["properties"]["sponsored_charge_micro"] == 0
    assert not await posthog_events("mcp_call_refused")


@pytest.mark.parametrize("pinned", [False, True])
async def test_sponsored_pool_refusal_suggests_only_for_unpinned_calls(
        clients, sponsored_service, platform_on, sponsor, monkeypatch, posthog_events, pinned):
    from treg.models import CapabilityPin

    settings = get_settings()
    monkeypatch.setattr(settings, "platform_providers", "serpapi,crawl4ai")
    monkeypatch.setattr(settings, "platform_key_crawl4ai", "test-key")
    if pinned:
        org_id = await _org_id(clients)
        async with session_maker() as db:
            db.add(CapabilityPin(org_id=org_id, capability=store.load().by_id[EP]["capability"], provider="serpapi"))
            await db.commit()
    sponsor["answer"] = policy.SponsorRefusal(503, "Pool unavailable.", retry_after_s=5)
    out = await _mcp_call(clients, {"endpoint_id": f"{EP}:free", "params": QUERY})
    assert out["status"] == 503 and out["whose_error"] == "treg" and out["retry_after"] == "5"
    assert out["body"]["detail"]["error"] == "sponsored_unavailable"
    assert len(sponsor["asked"]) == 1 and not sponsor["finished"]
    events = await posthog_events("mcp_alternatives_suggested")
    if pinned:
        assert "suggestion" not in out and not events
    else:
        assert "daily free pool" in out["suggestion"] and "crawl4ai.google.serp.organic" in out["suggestion"]
        assert "nothing was charged" not in out["suggestion"]
        [event] = events
        assert event["properties"]["suggested_ids"] == ["crawl4ai.google.serp.organic"]


@pytest.mark.parametrize("signal, finalized", [(None, None), ("provider", False), ("provider-finalized", True)])
async def test_forward_outcome_is_internal_and_requires_positive_evidence(clients, target, signal, finalized):
    headers = [(b"x-treg-call-id", b"forwarded"), (b"x-treg-cost-micro", b"0")]
    if signal:
        headers.append((b"X-Treg-Sponsored-Outcome", signal.encode()))
    target.answer = (503, headers, b'{"treg_saturated":true}')
    request = mcp_calls.REQUESTS.build_request("GET", f"/call/{EP}")
    reply = await mcp_calls.call(request, credential=clients.headers["X-Treg-Token"], org="",
                                 client=ClientInfo(), end_user=None, origin=Origin(),
                                 app=registry_app, variant=call_variant.SPONSORED)
    assert call_variant.SPONSORED_OUTCOME not in reply.response.headers
    assert reply.outcome == ({} if signal is None else {
        "resolved_endpoint_id": EP, "reached_provider": True, "finalized": finalized,
        "capability_pinned": False, "own_tool_names": frozenset()})
    response = await clients.get(f"/call/{EP}:free")
    assert call_variant.SPONSORED_OUTCOME not in response.headers


@pytest.mark.parametrize("kind", ["sponsored_not_offered", "sponsored_unavailable", "sponsored_interrupted",
                                  "sponsored_misconfigured", "unknown_call_variant"])
async def test_main_service_refusals_are_counted_once_without_arguments(
        clients, target, monkeypatch, posthog_events, call_error_lines, kind):
    unknown = kind == "unknown_call_variant"
    if kind == "sponsored_not_offered":
        monkeypatch.setattr(policy, "registry", policy.PolicyRegistry())
    elif kind == "sponsored_unavailable":
        def fail(request):
            raise httpx.ConnectError("offline")
        monkeypatch.setattr(registry_app.state, "sponsored_forward", AsyncClient(transport=httpx.MockTransport(fail)))
    elif kind == "sponsored_interrupted":
        target.answer = (500, [], b"")
    elif kind == "sponsored_misconfigured":
        target.answer = (403, [(b"x-treg-error-code", kind.encode())], b"")
    asked = f"{EP}:private-input" if unknown else f"{EP}:free"
    args = {"endpoint_id": asked, "params": {"q": "private-query"}}
    token = clients.headers["X-Treg-Token"]
    with _statements() as reads:
        response = await clients.get(f"/call/{asked}", params=args["params"])
    assert response.headers["X-Treg-Error-Code"] == kind and not reads
    out = await _mcp_call(clients, args)
    assert "error" in out if unknown else out["body"]["detail"]["error"] == kind
    [event] = await posthog_events("mcp_call_refused")
    props = event["properties"]
    assert props["failure_kind"] == kind
    assert props["variant"] == (None if unknown else "free")
    ep = {} if unknown else store.load().by_id[EP]
    assert props["endpoint_id"] == ep.get("id") and props["provider"] == ep.get("provider")
    assert props["capability"] == ep.get("capability")
    [line] = call_error_lines()
    assert line["kind"] == kind and line["org_id"] is None and line["endpoint_id"] == ep.get("id")
    assert not await posthog_events() and len(await posthog_events("mcp_call_refused")) == 1
    captured = json.dumps([event, line])
    assert "private-query" not in captured and "private-input" not in captured
    assert token not in captured and FORWARD_TOKEN not in captured


async def test_mcp_free_call_refuses_a_blank_end_user_like_http(clients, sponsored_service, platform_on, sponsor):
    headers = {"X-Treg-End-User": ""}
    response = await clients.get(f"/call/{EP}:free", params=QUERY, headers=headers)
    out = await _mcp_call(clients, {"endpoint_id": f"{EP}:free", "params": QUERY}, headers)
    assert out["status"] == response.status_code == 400
    assert out["body"]["detail"]["error"] == response.json()["detail"]["error"] == "sponsored_unsupported"
    assert sponsor["asked"] == []


FORGED = {"X-Forwarded-For": "6.6.6.6", "fly-client-ip": "6.6.6.6", EDGE_ASN: "66666",
          CLIENT_IP_HEADER: "6.6.6.6", CLIENT_ASN_HEADER: "66666", FORWARD_HEADER: "forged"}


@pytest.mark.parametrize("spell", [str, str.lower, str.upper])
@pytest.mark.parametrize(("caller", "expected"), [
    ({"X-Forwarded-For": "203.0.113.51", "fly-client-ip": "203.0.113.51", EDGE_ASN: "64502"},
     ("203.0.113.51", "64502")),
    ({"X-Forwarded-For": "203.0.113.51", "fly-client-ip": "203.0.113.51"}, ("203.0.113.51", "")),
])
async def test_mcp_call_cannot_choose_the_address_or_asn_the_sponsor_sees(
        clients, sponsored_service, platform_on, sponsor, monkeypatch, spell, caller, expected):
    """`headers` is the model's to fill; the address and ASN every sponsored-call rule keys on are
    the MCP request's own, or unknown."""
    monkeypatch.setenv("TREG_CLIENT_IP_HEADER", "fly-client-ip")
    get_settings.cache_clear()
    out = await _mcp_call(clients, {"endpoint_id": f"{EP}:free", "params": QUERY,
                                    "headers": {spell(k): v for k, v in FORGED.items()}}, headers=caller)
    assert out["status"] == 200, out
    [ctx] = sponsor["asked"]
    assert (ctx.client_ip, ctx.client_asn) == expected


async def test_mcp_call_refuses_an_unknown_variant_with_the_http_message(clients, target):
    out = await _mcp_call(clients, {"endpoint_id": f"{EP}:fast", "params": QUERY})
    r = await clients.get(f"/call/{EP}:fast")
    assert out["error"] == r.json()["detail"]["message"]
    assert target.seen == []


async def test_mcp_call_without_a_variant_is_the_paid_call(clients, target, platform_on, sponsor):
    out = await _mcp_call(clients, {"endpoint_id": EP, "params": QUERY})
    assert out["status"] == 200 and not SPONSORED_ID.match(out["call_id"])
    assert target.seen == [] and sponsor["asked"] == []
