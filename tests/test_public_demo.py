"""Public demo tokens are retired, but deployments may still hold leftover `pub-*@public-demo.treg.local`
identities and `Org.public_demo = True` rows.

Every identity resolver refuses `@public-demo.treg.local` tokens with 403, while any team whose
retained `Org.public_demo` column is `True` operates as an ordinary team without lockdown.
"""

from __future__ import annotations

import pytest
from httpx import AsyncClient

from treg import crypto
from treg.config import get_settings
from treg.domain.identity import api_keys as managed_keys
from treg.domain.identity.access import PUBLIC_DEMO_DOMAIN
from treg.infra.db import session_maker
from treg.models import Membership, Org, User


async def _org_with_stripe_tool(c: AsyncClient) -> int:
    org_id = next(o["org_id"] for o in (await c.get("/orgs")).json() if o["active"])
    s = await c.post("/secrets", json={"name": "STRIPE_KEY", "value": "rk_test_x"})
    assert s.status_code == 200, s.text
    t = await c.post("/tools", json={
        "name": "stripe", "base_url": "http://upstream/v1/charges", "secret_id": s.json()["id"]})
    assert t.status_code == 200, t.text
    return org_id


async def _leftover_public_demo_token(org_id: int, *, managed: bool) -> str:
    token = crypto.new_token()
    async with session_maker() as db:
        org = await db.get(Org, org_id)
        org.public_demo = True
        user = User(email=f"pub-{org.slug}@{PUBLIC_DEMO_DOMAIN}", demo=True)
        db.add(user)
        await db.flush()
        membership = Membership(
            user_id=user.id, org_id=org_id, role="viewer", token_hash=crypto.hash_token(token),
        )
        db.add(membership)
        await db.flush()
        if managed:
            await managed_keys.register_membership_token(
                db, membership, user, token, created_by="owner@example.dev", name="Public demo key",
            )
        await db.commit()
    return token


async def test_public_token_endpoints_are_removed(clients: AsyncClient):
    org_id = next(o["org_id"] for o in (await clients.get("/orgs")).json() if o["active"])
    assert (await clients.post(f"/orgs/{org_id}/public-token")).status_code == 404
    assert (await clients.delete(f"/orgs/{org_id}/public-token")).status_code == 404


@pytest.mark.parametrize("managed", [True, False])
@pytest.mark.parametrize("method, path, body", [
    ("GET", "/tools", None),
    ("POST", "/tools", {"name": "x", "base_url": "https://api.example.com"}),
    ("POST", "/call/stripe", None),
    ("GET", "/orgs", None),
    ("POST", "/orgs", {"name": "escaped"}),
    ("GET", "/auth/cli-token", None),
    ("POST", "/feedback", {"category": "other", "message": "From a leftover public demo token."}),
    ("POST", "/marks", {"call_id": "id", "basis": "bounced", "items": [{"verdict": "wrong", "index": 0}]}),
    ("POST", "/reviews", {"call_id": "id", "usefulness": "useful"}),
])
async def test_leftover_public_demo_token_reaches_nothing(
    clients: AsyncClient, managed: bool, method: str, path: str, body: dict | None,
):
    org_id = await _org_with_stripe_tool(clients)
    tok = await _leftover_public_demo_token(org_id, managed=managed)
    r = await clients.request(method, path, json=body, headers={"X-Treg-Token": tok})
    assert r.status_code == 403, r.text
    assert "public demo tokens are closed" in r.json()["detail"]


async def test_retained_public_demo_column_imposes_no_team_lockdown(
    clients: AsyncClient, monkeypatch,
):
    org_id = await _org_with_stripe_tool(clients)
    agent = await clients.post(f"/orgs/{org_id}/agents", json={"name": "worker", "role": "member"})
    assert agent.status_code == 200, agent.text
    agent_token = agent.json()["token"]

    async with session_maker() as db:
        org = await db.get(Org, org_id)
        org.public_demo = True
        await db.commit()

    # Non-admin member/agent mutations and platform-tier access are unsealed even when the
    # retained `org.public_demo` column is True in storage.
    s = await clients.post(
        "/secrets", headers={"X-Treg-Token": agent_token}, json={"name": "AGENT_KEY", "value": "v"},
    )
    assert s.status_code == 200, s.text

    monkeypatch.setenv("TREG_PLATFORM_KEY_TAVILY", "PLATFORM-TAVILY")
    monkeypatch.setenv("TREG_PLATFORM_PROVIDERS", "tavily")
    get_settings.cache_clear()
    try:
        access = await clients.get(
            "/catalog/endpoints/tavily.web.search/access",
            headers={"X-Treg-Token": agent_token},
        )
        assert access.status_code == 200, access.text
        assert access.json()["tier"] == "platform", access.json()
    finally:
        get_settings.cache_clear()


async def test_named_call_with_empty_path_has_no_trailing_slash(clients: AsyncClient):
    """A base pinned to a full resource (.../v1/charges) must relay AS-IS: Stripe 404s `/v1/charges/`."""
    await _org_with_stripe_tool(clients)
    r = await clients.post("/call/stripe", content="amount=1")
    assert r.status_code == 200, r.text
    assert r.json()["raw_path"] == "/v1/charges"
