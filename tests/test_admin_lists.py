"""The admin org and user lists page newest first and search on the server."""

from __future__ import annotations

import pytest
from httpx import ASGITransport, AsyncClient

from treg.api import app
from treg.config import get_settings
from treg.infra.db import reset_db, session_maker
from treg.models import Membership, Org, Tool, User

ADMIN = {"X-Treg-Token": "ENV-ADMIN-SECRET"}


@pytest.fixture
async def c(monkeypatch):
    monkeypatch.setenv("TREG_ADMIN_TOKEN", ADMIN["X-Treg-Token"])
    get_settings.cache_clear()
    await reset_db()
    async with session_maker() as db:
        for i in range(1, 8):
            org = Org(slug=f"team-{i}", name=f"Team {i}" if i != 5 else "Acme_Robots")
            user = User(email=f"user{i}@example.com" if i != 6 else "owner%6@example.com")
            db.add_all([org, user])
            await db.flush()
            db.add(Membership(org_id=org.id, user_id=user.id, role="owner", token_hash=f"t{i}"))
            if i == 3:
                db.add(Tool(org_id=org.id, name="echo", base_url="http://upstream", owner=user.email))
        await db.commit()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://registry") as client:
        yield client
    get_settings.cache_clear()


async def _ids(c, path: str, **params) -> list[int]:
    r = await c.get(path, headers=ADMIN, params=params)
    assert r.status_code == 200, r.text
    return [row["id"] for row in r.json()]


@pytest.mark.parametrize("path", ["/admin/orgs", "/admin/users"])
async def test_lists_page_newest_first_until_nothing_is_left(c, path):
    everything = await _ids(c, path, limit=200)
    assert everything == sorted(everything, reverse=True) and len(everything) >= 7
    first = await _ids(c, path, limit=3)
    second = await _ids(c, path, limit=3, before=first[-1])
    rest = await _ids(c, path, limit=200, before=second[-1])
    assert first + second + rest == everything
    assert await _ids(c, path, before=min(everything)) == []


async def test_users_search_by_part_of_the_email_or_the_id(c):
    users = (await c.get("/admin/users", headers=ADMIN, params={"limit": 200})).json()
    by_email = {u["email"]: u for u in users}
    assert [u["email"] for u in (await c.get("/admin/users", headers=ADMIN, params={"q": "USER3@"})).json()] == [
        "user3@example.com"]
    target = by_email["user4@example.com"]["id"]
    assert target in await _ids(c, "/admin/users", q=str(target))
    assert by_email["user4@example.com"]["orgs"] == [{"slug": "team-4", "role": "owner"}]


async def test_search_treats_like_wildcards_as_text(c):
    assert [u["email"] for u in (await c.get("/admin/users", headers=ADMIN, params={"q": "%6"})).json()] == [
        "owner%6@example.com"]
    assert [o["name"] for o in (await c.get("/admin/orgs", headers=ADMIN, params={"q": "E_r"})).json()] == [
        "Acme_Robots"]
    # As a wildcard `_` would match "Team 1" and "team-1"; as text nothing has "m_1".
    assert (await c.get("/admin/orgs", headers=ADMIN, params={"q": "m_1"})).json() == []


async def test_org_counts_cover_the_page(c):
    orgs = (await c.get("/admin/orgs", headers=ADMIN, params={"q": "team-3"})).json()
    assert [(o["slug"], o["members"], o["tools"], o["roles"]) for o in orgs] == [("team-3", 1, 1, {"owner": 1})]


@pytest.mark.parametrize("params", [{"limit": 0}, {"limit": 201}, {"before": 0}, {"q": "x" * 321}])
async def test_out_of_range_paging_is_refused(c, params):
    assert (await c.get("/admin/users", headers=ADMIN, params=params)).status_code == 422
