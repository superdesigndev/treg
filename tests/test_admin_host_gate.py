"""With TREG_ADMIN_HOSTS set, the super-admin routes answer only on the listed hosts."""

from __future__ import annotations

import pytest
from httpx import ASGITransport, AsyncClient

from conftest import verified_signup

from treg.api import app
from treg.config import get_settings
from treg.infra.db import reset_db

ADMIN = "ENV-ADMIN-SECRET"


@pytest.fixture
async def site(monkeypatch):
    monkeypatch.setenv("TREG_ADMIN_TOKEN", ADMIN)
    monkeypatch.setenv("TREG_ADMIN_HOSTS", '["treg-private"]')
    get_settings.cache_clear()
    await reset_db()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://registry") as client:
        yield client
    get_settings.cache_clear()


def _on(host: str) -> dict:
    return {"X-Treg-Token": ADMIN, "Host": host}


@pytest.mark.parametrize("path", ["/admin/stats", "/admin/orgs", "/admin/archive/panel", "/admin",
                                  "/admin/hub/listings", "/admin/showcase/apps"])
async def test_a_public_host_cannot_reach_admin_routes_even_with_the_admin_token(site, path):
    for host in ("treg.to", "treg-private.example.com", "evil-treg-private", "treg.to:443"):
        r = await site.get(path, headers=_on(host))
        assert r.status_code == 404, (host, r.text)
        assert r.json() == {"detail": "Not Found"}


async def test_a_write_from_a_public_host_never_reaches_the_route(site):
    r = await site.post("/admin/users/1/superadmin", headers=_on("treg.to"), json={"value": True})
    assert r.status_code == 404


@pytest.mark.parametrize("host", ["treg-private", "treg-private:10000", "TREG-PRIVATE."])
async def test_the_listed_host_keeps_admin_routes(site, host):
    r = await site.get("/admin/stats", headers=_on(host))
    assert r.status_code == 200, r.text
    assert "totals" in r.json()


async def test_other_routes_on_a_public_host_are_untouched(site):
    assert (await site.get("/meta", headers={"Host": "treg.to"})).status_code == 200
    assert (await site.get("/administer", headers={"Host": "treg.to"})).status_code == 404


async def test_the_dashboard_learns_where_admin_routes_live(site):
    token = (await verified_signup(site, json={"email": "boss@example.com"})).json()["token"]
    public = await site.get("/auth/me", headers={"X-Treg-Token": token, "Host": "treg.to"})
    private = await site.get("/auth/me", headers={"X-Treg-Token": token, "Host": "treg-private:10000"})
    assert public.json()["admin_routes"] is False
    assert private.json()["admin_routes"] is True


async def test_without_the_setting_every_host_serves_admin_routes(monkeypatch):
    monkeypatch.setenv("TREG_ADMIN_TOKEN", ADMIN)
    monkeypatch.delenv("TREG_ADMIN_HOSTS", raising=False)
    get_settings.cache_clear()
    await reset_db()
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://registry") as client:
            assert (await client.get("/admin/stats", headers=_on("treg.to"))).status_code == 200
    finally:
        get_settings.cache_clear()


@pytest.mark.parametrize("bad", ['["https://treg-private"]', '["treg-private:10000"]', '["a/b"]'])
def test_admin_hosts_take_bare_hostnames_only(monkeypatch, bad):
    monkeypatch.setenv("TREG_ADMIN_HOSTS", bad)
    get_settings.cache_clear()
    try:
        with pytest.raises(ValueError, match="admin_hosts"):
            get_settings()
    finally:
        monkeypatch.delenv("TREG_ADMIN_HOSTS")
        get_settings.cache_clear()
