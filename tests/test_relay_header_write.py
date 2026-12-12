"""The relay's `ON_WRITE` fires when the transport starts writing the request, not before: a
request that never got a connection was never sent."""

import asyncio
import socket

import httpx
import pytest

from treg.application.call.types import UpstreamRequest
from treg.infra.upstream import relay as relay_module
from treg.models import Tool


def _request():
    async def stream():
        yield b""

    async def read():
        return b""

    return UpstreamRequest(method="GET", raw_headers=(), query_items=(), body_stream=stream,
                           has_body=False, body_read=read)


def _tool(port):
    host = f"127.0.0.1:{port}"
    return Tool(org_id=1, name="local", owner="test", base_url=f"http://{host}", host=host,
                bindings=[])


@pytest.fixture(autouse=True)
def _local_upstream(monkeypatch):
    monkeypatch.setattr(relay_module.get_settings(), "proxy_ssrf_check", False)


async def _relay(port, marks):
    sent = relay_module.ON_SEND.set(lambda: marks.append("send"))
    wrote = relay_module.ON_WRITE.set(lambda: marks.append("write"))
    try:
        async with httpx.AsyncClient(trust_env=False) as client:
            return await relay_module.relay(
                _request(), f"http://127.0.0.1:{port}/x", _tool(port), {}, client)
    finally:
        relay_module.ON_WRITE.reset(wrote)
        relay_module.ON_SEND.reset(sent)


async def test_on_write_fires_once_the_request_headers_go_out():
    got_request = asyncio.Event()

    async def silent(reader, writer):
        await reader.readuntil(b"\r\n\r\n")
        got_request.set()
        await asyncio.sleep(10)
        writer.close()

    server = await asyncio.start_server(silent, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    marks: list[str] = []
    call = asyncio.create_task(_relay(port, marks))
    try:
        await asyncio.wait_for(got_request.wait(), 5)
        assert marks == ["send", "write"]
    finally:
        call.cancel()
        await asyncio.gather(call, return_exceptions=True)
        server.close()
        await server.wait_closed()


async def test_on_write_never_fires_when_no_connection_opens():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    marks: list[str] = []
    with pytest.raises(httpx.ConnectError):
        await _relay(port, marks)
    assert marks == ["send"]
