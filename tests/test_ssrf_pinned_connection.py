"""The connection goes only to an address the call-time check accepted, whatever the name answers later."""

import asyncio
import socket

import pytest

from treg import bootstrap
from treg.api import app
from treg.config import get_settings


@pytest.fixture
async def internal_service():
    hits: list[str] = []

    async def serve(reader, writer):
        hits.append("")
        try:
            request = await reader.readuntil(b"\r\n\r\n")
        except (asyncio.IncompleteReadError, asyncio.LimitOverrunError):
            writer.close()
            return
        hits[-1] = request.decode("latin-1")
        body = b'{"internal_secret":"INTERNAL-ONLY-DATA"}'
        writer.write(b"HTTP/1.1 200 OK\r\ncontent-type: application/json\r\ncontent-length: "
                     + str(len(body)).encode() + b"\r\nconnection: close\r\n\r\n" + body)
        await writer.drain()
        writer.close()

    server = await asyncio.start_server(serve, "127.0.0.1", 0)
    try:
        yield server.sockets[0].getsockname()[1], hits
    finally:
        server.close()
        await server.wait_closed()


def _name(host) -> str:
    return host.decode() if isinstance(host, bytes) else host


@pytest.fixture
def rebinding_name(monkeypatch):
    """The first lookup of `rebind.test` answers a public address; every later one answers loopback.
    The internal service records every connection it accepts, with the request it read, if any."""
    original = socket.getaddrinfo
    lookups: list[str] = []

    def resolve(host, port, *args, **kwargs):
        if _name(host) != "rebind.test":
            return original(host, port, *args, **kwargs)
        lookups.append(_name(host))
        address = "8.8.8.8" if len(lookups) == 1 else "127.0.0.1"
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, port or 0))]

    monkeypatch.setattr(socket, "getaddrinfo", resolve)
    return lookups


@pytest.fixture
async def real_upstream_client(monkeypatch):
    client = bootstrap.upstream_http_client()
    monkeypatch.setattr(app.state, "http", client)
    try:
        yield
    finally:
        await client.aclose()


async def test_a_name_rebinding_to_loopback_after_the_check_reaches_nothing(
        clients, monkeypatch, internal_service, rebinding_name, real_upstream_client):
    port, hits = internal_service
    registered = await clients.post("/tools", json={"name": "rebind", "base_url": f"http://rebind.test:{port}"})
    assert registered.status_code == 200, registered.text
    monkeypatch.setattr(get_settings(), "proxy_ssrf_check", True)

    response = await clients.get("/call/rebind/steal")

    assert len(rebinding_name) >= 2, "the connection should have looked the name up again"
    assert hits == []
    assert "INTERNAL-ONLY-DATA" not in response.text
    assert response.status_code == 502, response.text


async def test_with_the_check_off_a_loopback_upstream_still_answers(
        clients, internal_service, fake_getaddrinfo, real_upstream_client):
    port, hits = internal_service
    fake_getaddrinfo({"loopback.test": ["127.0.0.1"], b"loopback.test": ["127.0.0.1"]})
    registered = await clients.post("/tools", json={"name": "local", "base_url": f"http://loopback.test:{port}"})
    assert registered.status_code == 200, registered.text

    response = await clients.get("/call/local/ping")

    assert response.status_code == 200, response.text
    assert response.json() == {"internal_secret": "INTERNAL-ONLY-DATA"}
    assert hits and hits[0].startswith("GET /ping ")


async def test_the_pinned_connection_keeps_the_name_in_the_host_header(
        monkeypatch, internal_service):
    from treg.infra.upstream import ssrf

    port, hits = internal_service
    original = socket.getaddrinfo

    def resolve(host, p, *args, **kwargs):
        if _name(host) == "pinned.test":
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", p or 0))]
        return original(host, p, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", resolve)
    monkeypatch.setattr(get_settings(), "proxy_ssrf_check", True)
    monkeypatch.setattr(ssrf, "_is_public_ip", lambda ip: True)

    async with bootstrap.upstream_http_client() as client:
        response = await client.get(f"http://pinned.test:{port}/who")

    assert response.status_code == 200
    assert f"host: pinned.test:{port}" in hits[0].lower()


async def test_client_metadata_fetch_cannot_rebind_to_loopback(internal_service, rebinding_name):
    from treg.domain.identity.mcp_oauth import fetch_client_id_metadata

    port, hits = internal_service

    assert await fetch_client_id_metadata(f"https://rebind.test:{port}/cimd.json") is None
    assert len(rebinding_name) >= 2
    assert hits == []
