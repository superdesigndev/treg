"""With TREG_ADMIN_PORT set, the super-admin routes answer only on connections accepted there."""

from __future__ import annotations

import pytest
from httpx import ASGITransport, AsyncClient

from treg.api import app
from treg.config import get_settings
from treg.infra.db import reset_db

ADMIN = "ENV-ADMIN-SECRET"
TOKEN = {"X-Treg-Token": ADMIN}


@pytest.fixture
async def server(monkeypatch):
    monkeypatch.setenv("TREG_ADMIN_TOKEN", ADMIN)
    monkeypatch.setenv("TREG_ADMIN_PORT", "10001")
    get_settings.cache_clear()
    await reset_db()
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://treg:10000") as public, \
            AsyncClient(transport=transport, base_url="http://treg:10001") as private:
        yield public, private
    get_settings.cache_clear()


@pytest.mark.parametrize("path", ["/admin/stats", "/admin/orgs", "/admin/archive", "/admin",
                                  "/admin/hub/listings", "/admin/showcase/apps"])
async def test_the_public_port_never_serves_admin_routes_even_with_the_admin_token(server, path):
    public, _ = server
    for headers in (TOKEN, TOKEN | {"Host": "treg:10001"}, TOKEN | {"X-Forwarded-Port": "10001"}):
        r = await public.get(path, headers=headers)
        assert r.status_code == 404, (headers, r.text)
        assert r.json() == {"detail": "Not Found"}


async def test_a_write_on_the_public_port_never_reaches_the_route(server):
    public, _ = server
    r = await public.post("/admin/users/1/superadmin", headers=TOKEN, json={"value": True})
    assert r.status_code == 404


async def test_the_admin_port_keeps_admin_routes_and_their_authorization(server):
    _, private = server
    r = await private.get("/admin/stats", headers=TOKEN)
    assert r.status_code == 200, r.text
    assert "totals" in r.json()
    assert (await private.get("/admin/stats")).status_code == 401


async def test_other_routes_on_the_public_port_are_untouched(server):
    public, _ = server
    assert (await public.get("/meta")).status_code == 200
    assert (await public.get("/administer")).status_code == 404


async def test_without_the_setting_the_one_port_serves_admin_routes(monkeypatch):
    monkeypatch.setenv("TREG_ADMIN_TOKEN", ADMIN)
    monkeypatch.delenv("TREG_ADMIN_PORT", raising=False)
    get_settings.cache_clear()
    await reset_db()
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://treg:10000") as client:
            assert (await client.get("/admin/stats", headers=TOKEN)).status_code == 200
    finally:
        get_settings.cache_clear()


def test_the_admin_port_must_differ_from_the_public_one(monkeypatch):
    from treg import __main__ as entry

    monkeypatch.setenv("TREG_ADMIN_PORT", "10000")
    get_settings.cache_clear()
    try:
        with pytest.raises(SystemExit, match="must differ from PORT"):
            entry._admin_port(10000)
        assert entry._admin_port(10002) == 10000
    finally:
        get_settings.cache_clear()


@pytest.mark.parametrize("workers", ["1", "8"])
def test_both_ports_share_the_configured_workers(monkeypatch, workers):
    import uvicorn
    import uvicorn.supervisors
    from treg import __main__ as entry

    ran: dict = {}

    class Supervisor:
        def __init__(self, config, target, sockets):
            ran.update(workers=config.workers, ports=[s.getsockname()[1] for s in sockets])

        def run(self):
            ran["supervised"] = True

    def serve(self, sockets=None):
        ran.update(workers=self.config.workers, ports=[s.getsockname()[1] for s in sockets], supervised=False)
        self.started = True

    monkeypatch.setenv("WEB_CONCURRENCY", workers)
    monkeypatch.setattr(uvicorn.supervisors, "Multiprocess", Supervisor)
    monkeypatch.setattr(uvicorn.Server, "run", serve)
    import socket
    with socket.socket() as one, socket.socket() as other:  # both held, so the two ports differ
        for probe in (one, other):
            probe.bind(("127.0.0.1", 0))
        ports = [one.getsockname()[1], other.getsockname()[1]]
    entry._serve_two_ports(*ports)
    assert ran == {"workers": int(workers), "ports": ports, "supervised": workers != "1"}
