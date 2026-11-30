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


# ---- connect links --------------------------------------------------------------------------
import pytest  # noqa: E402
from urllib.parse import parse_qs, urlsplit  # noqa: E402

from treg.config import get_settings  # noqa: E402
from treg.domain.connections import end_users as rules  # noqa: E402
from treg.models import Tool  # noqa: E402

GSC = "google-search-console"


@pytest.fixture
def treg_google_app(monkeypatch):
    monkeypatch.setenv("TREG_GOOGLE_CLIENT_ID", "treg-google-cid")
    monkeypatch.setenv("TREG_GOOGLE_CLIENT_SECRET", "treg-google-csec")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


async def _org_id() -> int:
    async with session_maker() as db:
        return (await db.execute(select(Org.id))).scalars().one()


async def _allow_hosts(clients: AsyncClient, *hosts: str):
    r = await clients.patch(f"/orgs/{await _org_id()}/settings",
                            json={"connect_return_hosts": list(hosts)})
    assert r.status_code == 200, r.text
    return r.json()


async def _link(clients: AsyncClient, eid: str = "cust_42", **body):
    return await clients.post(f"/end-users/{eid}/connect", json={"provider": GSC, **body})


async def _end_user_secrets(eid: str) -> list[Secret]:
    async with session_maker() as db:
        end_user = (await db.execute(select(EndUser).where(EndUser.external_id == eid))).scalars().one()
        return list((await db.execute(select(Secret).where(
            Secret.end_user_id == end_user.id))).scalars().all())


async def test_an_end_user_connects_through_tregs_app_and_gets_no_tool_of_its_own(
    clients: AsyncClient, treg_google_app,
):
    link = await _link(clients)
    assert link.status_code == 200, link.text
    body = link.json()
    assert body["end_user"] == "cust_42" and body["provider"] == GSC
    assert "client_id=treg-google-cid" in body["consent_url"]
    cb = await clients.get(f"/oauth/callback?code=AUTHCODE&state={body['state']}")
    assert cb.status_code == 200, cb.text
    assert (await clients.get(f"/oauth/status/{body['state']}")).json()["status"] == "done"

    [secret] = await _end_user_secrets("cust_42")
    assert secret.provider == GSC and secret.kind == "oauth"
    async with session_maker() as db:
        assert (await db.execute(select(Tool))).scalars().all() == []
    assert secret.id not in {c["id"] for c in (await clients.get("/connections")).json()}


async def test_connecting_again_replaces_the_end_users_connection(clients: AsyncClient, treg_google_app):
    for _ in range(2):
        state = (await _link(clients)).json()["state"]
        await clients.get(f"/oauth/callback?code=AUTHCODE&state={state}")
    assert len(await _end_user_secrets("cust_42")) == 1
    state = (await _link(clients, "cust_43")).json()["state"]
    await clients.get(f"/oauth/callback?code=AUTHCODE&state={state}")
    assert len(await _end_user_secrets("cust_43")) == 1


async def test_return_url_must_be_on_a_listed_host(clients: AsyncClient, treg_google_app):
    url = "https://app.example.com/settings?tab=accounts"
    refused = await _link(clients, return_url=url)
    assert refused.status_code == 422 and "return hosts" in refused.text
    assert (await _allow_hosts(clients, "App.Example.com"))["connect_return_hosts"] == ["app.example.com"]

    state = (await _link(clients, return_url=url)).json()["state"]
    cb = await clients.get(f"/oauth/callback?code=AUTHCODE&state={state}")
    assert cb.status_code == 303
    target = urlsplit(cb.headers["location"])
    assert (target.scheme, target.netloc, target.path) == ("https", "app.example.com", "/settings")
    assert parse_qs(target.query) == {"tab": ["accounts"], "treg_connect": ["connected"], "provider": [GSC]}
    assert "AUTHCODE" not in cb.headers["location"] and state not in cb.headers["location"]


async def test_a_refused_consent_goes_back_marked_failed(clients: AsyncClient, treg_google_app):
    await _allow_hosts(clients, "app.example.com")
    state = (await _link(clients, return_url="https://app.example.com/back")).json()["state"]
    cb = await clients.get(f"/oauth/callback?error=access_denied&state={state}")
    assert cb.status_code == 303
    query = parse_qs(urlsplit(cb.headers["location"]).query)
    assert query["treg_connect"] == ["failed"] and query["reason"] == ["authorization_failed"]


async def test_bad_end_user_ids_and_hosts_are_refused(clients: AsyncClient, treg_google_app):
    assert (await _link(clients, "has space")).status_code in {404, 422}
    assert (await _link(clients, "x" * 129)).status_code == 422
    bad = await clients.patch(f"/orgs/{await _org_id()}/settings",
                              json={"connect_return_hosts": ["https://app.example.com"]})
    assert bad.status_code == 422


@pytest.mark.parametrize("url", [
    "http://app.example.com/back",
    "https://evil.example@app.example.com/back",
    "https://app.example.com.evil.example/back",
    "https://evil.example/back",
    "https://app.example.com/back#frag",
    "https://app.example.com\\@evil.example/",
    "javascript:alert(1)",
    "//app.example.com/back",
])
def test_return_url_tricks_are_refused(url):
    with pytest.raises(rules.EndUserRuleError):
        rules.valid_return_url(url, ["app.example.com"])


def test_a_listed_host_with_a_port_and_query_is_accepted():
    url = "https://app.example.com:8443/back?x=1"
    assert rules.valid_return_url(url, ["app.example.com"]) == url


async def test_a_team_reconnect_cannot_aim_at_an_end_users_connection(clients: AsyncClient, treg_google_app):
    state = (await _link(clients)).json()["state"]
    await clients.get(f"/oauth/callback?code=AUTHCODE&state={state}")
    [secret] = await _end_user_secrets("cust_42")
    r = await clients.post("/oauth/start", json={"provider": GSC, "connection_id": secret.id})
    assert r.status_code == 404
