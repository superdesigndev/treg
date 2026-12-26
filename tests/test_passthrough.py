"""URL-passthrough + faithful relay.

The agent passes the REAL upstream URL (it already knows the API); treg resolves the tool by
host + longest base_url prefix, injects, and relays everything verbatim (methods, all query
params incl. duplicates, arbitrary headers, cookies, body) — touching only transport headers,
our control token, and the injected credential.
"""

from __future__ import annotations

import asyncio

import httpx
import pytest
from httpx import AsyncClient

from treg.api import app


class _CloseTrackingStream(httpx.AsyncByteStream):
    def __init__(self, chunks: int = 1000) -> None:
        self.chunks = chunks
        self.close_calls = 0
        self.chunks_yielded = 0
        self.exhausted = False

    async def __aiter__(self):
        for _ in range(self.chunks):
            self.chunks_yielded += 1
            yield b"chunk"
            await asyncio.sleep(0)
        self.exhausted = True

    async def aclose(self) -> None:
        self.close_calls += 1


class _CloseTrackingTransport(httpx.AsyncBaseTransport):
    def __init__(self, stream: _CloseTrackingStream) -> None:
        self.stream = stream

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={"Content-Type": "application/json"},
                              stream=self.stream, request=request)


async def _register(c: AsyncClient, name: str, base_url: str, value: str = "SEK") -> None:
    sid = (await c.post("/secrets", json={"name": f"{name}-k", "value": value})).json()["id"]
    r = await c.post("/tools", json={"name": name, "base_url": base_url, "secret_id": sid})
    assert r.status_code == 200, r.text


async def test_passthrough_resolves_by_url_and_injects(clients: AsyncClient):
    await _register(clients, "intercom", "https://api.intercom.io")
    r = await clients.get("/call/https://api.intercom.io/echo?per_page=5")
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["auth"] == "Bearer SEK"          # credential injected by treg
    assert d["query"]["per_page"] == "5"      # caller's real query preserved


async def test_completed_relay_closes_the_upstream_response(clients: AsyncClient):
    """A downstream disconnect must run the close task before httpx exhausts its own iterator."""
    stream = _CloseTrackingStream()
    tracked = AsyncClient(transport=_CloseTrackingTransport(stream), base_url="http://tracked")
    original = app.state.http
    app.state.http = tracked
    try:
        await _register(clients, "tracked", "http://tracked")
        response_started = asyncio.Event()
        five_chunks_sent = asyncio.Event()
        body_chunks = 0
        request_delivered = False

        async def receive():
            nonlocal request_delivered
            if not request_delivered:
                request_delivered = True
                return {"type": "http.request", "body": b"", "more_body": False}
            await response_started.wait()
            await five_chunks_sent.wait()
            return {"type": "http.disconnect"}

        async def send(message):
            nonlocal body_chunks
            if message["type"] == "http.response.start":
                assert message["status"] == 200
                response_started.set()
            elif message["type"] == "http.response.body" and message.get("body"):
                body_chunks += 1
                if body_chunks == 5:
                    five_chunks_sent.set()

        token = clients.headers["X-Treg-Token"].encode("latin-1")
        scope = {
            "type": "http",
            "asgi": {"version": "3.0", "spec_version": "2.3"},
            "http_version": "1.1",
            "method": "GET",
            "scheme": "http",
            "path": "/call/tracked/resource",
            "raw_path": b"/call/tracked/resource",
            "query_string": b"",
            "root_path": "",
            "headers": [(b"host", b"registry"), (b"x-treg-token", token)],
            "client": ("127.0.0.1", 50000),
            "server": ("registry", 80),
        }
        async with asyncio.timeout(2):
            await app(scope, receive, send)

        assert body_chunks >= 5
        assert stream.exhausted is False
        assert stream.chunks_yielded < 1000
        assert stream.close_calls == 1
    finally:
        app.state.http = original
        await tracked.aclose()


async def test_fully_consumed_relay_closes_the_upstream_response_once(clients: AsyncClient):
    stream = _CloseTrackingStream(chunks=3)
    tracked = AsyncClient(transport=_CloseTrackingTransport(stream), base_url="http://tracked-full")
    original = app.state.http
    app.state.http = tracked
    try:
        await _register(clients, "tracked-full", "http://tracked-full")
        response = await clients.get("/call/tracked-full/resource")

        assert response.status_code == 200
        assert response.content == b"chunk" * 3
        assert stream.exhausted is True
        assert stream.close_calls == 1
    finally:
        app.state.http = original
        await tracked.aclose()


@pytest.mark.parametrize("value", [
    'OAuth "Facebook Platform" "invalid_token" "La sesión caducó’"'.encode(),
    b'Bearer error="invalid_token", error_description="d\xe9j\xe0 expir\xe9"',
])
async def test_non_ascii_upstream_header_is_relayed_byte_for_byte(clients: AsyncClient, value: bytes):
    def answer(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, headers=[(b"WWW-Authenticate", value),
                                            (b"Content-Type", b"application/json")],
                              stream=_CloseTrackingStream(chunks=1), request=request)

    upstream = AsyncClient(transport=httpx.MockTransport(answer), base_url="http://utf8-upstream")
    original = app.state.http
    app.state.http = upstream
    try:
        await _register(clients, "utf8-upstream", "http://utf8-upstream")
        r = await clients.get("/call/utf8-upstream/me")

        assert r.status_code == 401, r.text
        assert r.content == b"chunk"
        assert [v for k, v in r.headers.raw if k.lower() == b"www-authenticate"] == [value]
    finally:
        app.state.http = original
        await upstream.aclose()


async def test_interrupted_relay_closes_the_upstream_response_once(clients: AsyncClient):
    class InterruptedStream(_CloseTrackingStream):
        async def __aiter__(self):
            self.chunks_yielded += 1
            yield b"partial"
            raise httpx.ReadError("provider stream interrupted")

    stream = InterruptedStream()
    tracked = AsyncClient(transport=_CloseTrackingTransport(stream), base_url="http://tracked-error")
    original = app.state.http
    app.state.http = tracked
    try:
        await _register(clients, "tracked-error", "http://tracked-error")
        with pytest.raises(httpx.ReadError, match="provider stream interrupted"):
            await clients.get("/call/tracked-error/resource")

        assert stream.close_calls == 1
    finally:
        app.state.http = original
        await tracked.aclose()


async def test_control_infra_headers_and_treg_cookie_stripped(clients: AsyncClient):
    await _register(clients, "sec", "https://api.sec.com")
    active_org = next(row["slug"] for row in (await clients.get("/orgs")).json() if row["active"])
    r = await clients.get(
        "/call/https://api.sec.com/echo",
        headers={
            "X-Treg-Org": active_org, "ngrok-skip-browser-warning": "1", "X-Treg-Key-Protocol": "1",
            "X-Forwarded-For": "1.2.3.4", "X-Forwarded-Proto": "https", "Via": "1.1 edge",
            "CF-Connecting-IP": "1.2.3.4", "True-Client-IP": "1.2.3.4", "CF-Ray": "0-PDX",
            "CDN-Loop": "cloudflare", "X-Keep": "yes", "Cookie": "treg_session=SECRET; keep=1; treg_oauth_state=xyz",
        },
    )
    h = r.json()["headers"]
    for leak in ("x-treg-org", "ngrok-skip-browser-warning", "x-forwarded-for", "x-forwarded-proto", "via",
                 "cf-connecting-ip", "true-client-ip", "cf-ray", "cdn-loop"):
        assert leak not in h, f"{leak} leaked upstream"
    assert "x-treg-token" not in h     # our control header never leaks upstream
    assert h["x-keep"] == "yes"        # unrelated caller header preserved
    assert "cookie" not in h           # a jar holding treg's cookies is the browser's, none of it upstream's


_POSTHOG_COOKIE = ("ph_phc_x_posthog=%7B%22distinct_id%22%3A%22someone%40example.com%22%7D; "
                   "intercom-id-abc=4edbf8a0; intercom-device-id-abc=866a1acb")


@pytest.mark.parametrize(("cookie", "browser"), [
    (f"treg_entry_surface=app; {_POSTHOG_COOKIE}; treg_session=SECRET", {}),
    (_POSTHOG_COOKIE, {"Sec-Fetch-Site": "same-origin", "Sec-Fetch-Mode": "cors"}),
    (_POSTHOG_COOKIE, {"Sec-Fetch-Mode": "navigate"}),
])
async def test_a_browsers_cookies_never_reach_the_upstream(clients: AsyncClient, cookie, browser):
    await _register(clients, "sec", "https://api.sec.com")
    r = await clients.get("/call/https://api.sec.com/echo", headers={"Cookie": cookie, **browser})
    assert r.status_code == 200, r.text
    assert "cookie" not in r.json()["headers"]


async def test_a_cookie_an_agent_writes_is_relayed(clients: AsyncClient):
    await _register(clients, "sec", "https://api.sec.com")
    r = await clients.get("/call/https://api.sec.com/echo", headers={"Cookie": "sid=abc; theme=dark"})
    assert r.json()["headers"]["cookie"] == "sid=abc; theme=dark"


async def test_longest_prefix_wins(clients: AsyncClient):
    await _register(clients, "broad", "https://api.g2.com", value="BROAD")
    await _register(clients, "narrow", "https://api.g2.com/v2", value="NARROW")
    r = await clients.get("/call/https://api.g2.com/v2/echo")
    assert r.json()["auth"] == "Bearer NARROW"  # the more specific tool is chosen


async def test_ambiguous_host_409(clients: AsyncClient):
    await _register(clients, "g1", "https://api.same.com")
    await _register(clients, "g2", "https://api.same.com")  # identical base -> tie
    r = await clients.get("/call/https://api.same.com/echo")
    assert r.status_code == 409
    detail = r.json()["detail"]
    assert "'g1'" in detail and "'g2'" in detail
    assert "/call/<name>/<path>" in detail


async def test_encoded_slash_preserved_passthrough_form(clients: AsyncClient):
    await _register(clients, "npmreg2", "https://registry.npm2.test")
    r = await clients.put("/call/https://registry.npm2.test/@superdesign%2ftreg", content=b"{}")
    assert r.status_code == 200, r.text
    assert r.json()["raw_path"].endswith("/@superdesign%2ftreg")


async def test_treg_marks_its_own_call_errors(clients: AsyncClient):
    """A caller cannot otherwise tell treg's 404 ("no tool registered for that host") from the
    vendor's own 404 — both are a status and some JSON. `X-Treg-Error` is the distinction the local
    proxy needs to explain a failure without ever rewriting a real vendor response. It is only ever
    ADDED: the status and body are unchanged."""
    r = await clients.get("/call/https://api.nobody-registered.com/thing")
    assert r.status_code == 404
    assert r.headers.get("x-treg-error") == "1"
    assert r.json()["detail"]                       # the original body is untouched

    await _register(clients, "marked", "https://api.marked.com")
    ok = await clients.get("/call/https://api.marked.com/echo")
    assert ok.status_code == 200 and "x-treg-error" not in ok.headers   # a real relay is not tagged

    other = await clients.get("/tools/by-name/ghost")                   # not a /call/ path
    assert other.status_code == 404 and "x-treg-error" not in other.headers
