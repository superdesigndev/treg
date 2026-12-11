"""A hub tool whose upstream is another treg (e.g. treg.to) must pass the caller's per-call ceiling
`X-Treg-Route-Max-Cost` through; without it the upstream treg falls back to its default ceiling and a
paid call the caller capped at 0 goes through. Every other `x-treg-*` header stays ours and is dropped."""

import asyncio

import httpx
import pytest

from treg.application.call.types import UpstreamRequest
from treg.infra.upstream import relay as relay_module
from treg.models import Tool


def _request(headers):
    async def stream():
        yield b""

    async def read():
        return b""

    raw = tuple((k.encode("latin-1"), v.encode("latin-1")) for k, v in headers)
    return UpstreamRequest(method="GET", raw_headers=raw, query_items=(), body_stream=stream,
                           has_body=False, body_read=read)


@pytest.fixture(autouse=True)
def _local_upstream(monkeypatch):
    monkeypatch.setattr(relay_module.get_settings(), "proxy_ssrf_check", False)


async def _headers_seen_upstream(headers):
    seen: dict[str, str] = {}

    async def upstream(reader, writer):
        head = await reader.readuntil(b"\r\n\r\n")
        for line in head.decode("latin-1").split("\r\n")[1:]:
            if ":" in line:
                k, v = line.split(":", 1)
                seen[k.strip().lower()] = v.strip()
        writer.write(b"HTTP/1.1 200 OK\r\ncontent-length: 0\r\nconnection: close\r\n\r\n")
        await writer.drain()
        writer.close()

    server = await asyncio.start_server(upstream, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    host = f"127.0.0.1:{port}"
    tool = Tool(org_id=1, name="local", owner="test", base_url=f"http://{host}", host=host, bindings=[])
    try:
        async with httpx.AsyncClient(trust_env=False) as client:
            resp = await relay_module.relay(_request(headers), f"http://{host}/x", tool, {}, client)
            close = getattr(resp, "aclose", None)
            if close is not None:
                await close()
    finally:
        server.close()
        await server.wait_closed()
    return seen


async def test_route_max_cost_reaches_the_upstream():
    seen = await _headers_seen_upstream([("X-Treg-Route-Max-Cost", "0")])
    assert seen.get("x-treg-route-max-cost") == "0"


async def test_other_treg_headers_stay_dropped():
    seen = await _headers_seen_upstream([("X-Treg-Token", "caller-secret"), ("X-Treg-Run-Id", "r1"),
                                         ("X-Treg-Route-Max-Cost", "0.15")])
    assert "x-treg-token" not in seen
    assert "x-treg-run-id" not in seen
    assert seen.get("x-treg-route-max-cost") == "0.15"
