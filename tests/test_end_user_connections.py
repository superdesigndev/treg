"""An end user's connection is never used, listed or swept as one of the team's own."""

from __future__ import annotations

from httpx import AsyncClient
from sqlmodel import select

from treg.application import connect as connect_use_cases
from treg.application.call.resolve import _marketplace_secret
from treg.infra.db import session_maker
from treg.models import EndUser, Org, Secret


async def _seed(*, team: bool) -> tuple[int, int, int | None]:
    """The signed-up team, one end user with a Search Console connection, and optionally the
    team's own Search Console connection. Returns (org_id, end-user secret id, team secret id)."""
    async with session_maker() as db:
        org_id = (await db.execute(select(Org.id))).scalars().one()
        end_user = EndUser(org_id=org_id, external_id="cust_42")
        db.add(end_user)
        await db.flush()
        team_secret = None
        if team:
            team_secret = Secret(org_id=org_id, name="google-search-console", kind="oauth",
                                 value="sealed", provider="google-search-console",
                                 health_status="ok")
            db.add(team_secret)
            await db.flush()
        # Newer than the team's row on purpose: "newest wins" must not reach across.
        end_user_secret = Secret(org_id=org_id, name="google-search-console", kind="oauth",
                                 value="sealed", provider="google-search-console",
                                 end_user_id=end_user.id, health_status="ok")
        db.add(end_user_secret)
        await db.commit()
        return org_id, end_user_secret.id, team_secret.id if team_secret else None


async def test_catalog_credential_never_falls_to_an_end_user_connection(clients: AsyncClient):
    org_id, _, team_id = await _seed(team=True)
    async with session_maker() as db:
        assert (await _marketplace_secret("google-search-console", org_id, db)).id == team_id
        picked = await _marketplace_secret("google-search-console", org_id, db, methods=("oauth", ""))
        assert picked is None or picked.id == team_id


async def test_an_end_user_connection_alone_is_no_team_credential(clients: AsyncClient):
    org_id, _, _ = await _seed(team=False)
    async with session_maker() as db:
        assert await _marketplace_secret("google-search-console", org_id, db) is None
        assert await _marketplace_secret("google-search-console", org_id, db, methods=("oauth", "")) is None


async def test_end_user_connection_names_do_not_push_the_team_onto_a_suffix(clients: AsyncClient):
    org_id, _, _ = await _seed(team=False)
    async with session_maker() as db:
        assert await connect_use_cases._free_connection_name(
            "google-search-console", org_id, db) == "google-search-console"


async def test_team_lists_leave_end_user_connections_out(clients: AsyncClient):
    org_id, end_user_id, team_id = await _seed(team=True)
    listed = {c["id"] for c in await connect_use_cases.list_connections(org_id=org_id)}
    assert team_id in listed and end_user_id not in listed
    secrets = (await clients.get("/secrets")).json()
    assert end_user_id not in {s["id"] for s in secrets}


async def test_health_run_leaves_end_user_connections_alone(clients: AsyncClient):
    _, end_user_id, _ = await _seed(team=False)
    r = await clients.post("/health/run")
    assert r.status_code == 200, r.text
    assert end_user_id not in {s.get("id") for s in r.json()["all"]}
    async with session_maker() as db:
        assert (await db.get(Secret, end_user_id)).health_status == "ok"
