"""An end user's connection is never used, listed or swept as one of the team's own."""

from __future__ import annotations

from datetime import date

import pytest
from httpx import AsyncClient
from sqlalchemy import update
from sqlmodel import select

from treg.application import connect as connect_use_cases
from treg.application.call.resolve import _marketplace_secret
from treg.infra.db import session_maker
from treg.models import CallRecord, EndUser, EndUserJob, Membership, Org, Secret, User

from test_asynctasks import minimax_platform  # noqa: F401
from test_capacity_overflow import overflow_on  # noqa: F401
from test_marketplace_call import platform_on  # noqa: F401
from test_routing import enrichment_on  # noqa: F401


@pytest.fixture
async def clients(clients: AsyncClient):
    """The signed-up team, with Managed Auth turned on for it."""
    async with session_maker() as db:
        await db.execute(update(Org).values(end_users_enabled=True, end_user_providers=[
            "facebook", "google-analytics", "google-search-console", "instagram", "x"]))
        await db.commit()
    return clients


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
    # Two links made before either consent finishes (a resent invite) still leave one connection.
    first, second = [(await _link(clients, "cust_44")).json()["state"] for _ in range(2)]
    for state in (first, second):
        await clients.get(f"/oauth/callback?code=AUTHCODE&state={state}")
    assert len(await _end_user_secrets("cust_44")) == 1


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


# ---- calling as an end user -------------------------------------------------------------------
from treg.application.call import service as call_service  # noqa: E402


@pytest.fixture
def used(monkeypatch):
    """The credentials each relayed call carried, as the set of secret ids, in call order."""
    seen: list[set[int]] = []
    real = call_service.relay

    async def _relay(request, upstream_url, tool, secrets, *args, **kwargs):
        seen.append({b["secret_id"] for b in tool.bindings if b.get("secret_id") is not None})
        assert set(secrets) >= seen[-1]
        return await real(request, upstream_url, tool, secrets, *args, **kwargs)

    monkeypatch.setattr(call_service, "relay", _relay)
    return seen


async def _team_connects(clients: AsyncClient) -> int:
    state = (await clients.post("/oauth/start", json={"provider": GSC})).json()["state"]
    assert (await clients.get(f"/oauth/callback?code=AUTHCODE&state={state}")).status_code == 200
    return (await clients.get(f"/oauth/status/{state}")).json()["secret_id"]


async def _end_user_connects(clients: AsyncClient, eid: str) -> int:
    state = (await _link(clients, eid)).json()["state"]
    assert (await clients.get(f"/oauth/callback?code=AUTHCODE&state={state}")).status_code == 200
    [secret] = await _end_user_secrets(eid)
    return secret.id


def _as(eid: str) -> dict:
    return {"X-Treg-End-User": eid}


async def test_a_catalog_call_runs_on_the_named_end_users_connection(
    clients: AsyncClient, treg_google_app, used,
):
    team = await _team_connects(clients)
    cust_42 = await _end_user_connects(clients, "cust_42")
    cust_43 = await _end_user_connects(clients, "cust_43")
    for headers, expected in (({}, team), (_as("cust_42"), cust_42), (_as("cust_43"), cust_43)):
        r = await clients.get(f"/call/{GSC}.sites", headers=headers)
        assert r.status_code == 200, r.text
        assert used[-1] == {expected}


async def test_an_end_user_without_that_connection_never_falls_back_to_the_team(
    clients: AsyncClient, treg_google_app, used,
):
    await _team_connects(clients)
    await _link(clients, "cust_43")  # known end user, consent never finished
    for eid in ("cust_43", "nobody"):
        r = await clients.get(f"/call/{GSC}.sites", headers=_as(eid))
        assert r.status_code == 404, (eid, r.text)
        assert "end_user_not_connected" in r.text
    assert used == []


async def test_an_end_user_call_needs_no_team_connection(clients: AsyncClient, treg_google_app, used):
    cust_42 = await _end_user_connects(clients, "cust_42")
    r = await clients.get(f"/call/{GSC}.sites", headers=_as("cust_42"))
    assert r.status_code == 200, r.text
    assert used[-1] == {cust_42}
    assert (await clients.get(f"/call/{GSC}.sites")).status_code != 200


async def test_an_end_user_call_is_never_sent_again_on_tregs_key(
    clients: AsyncClient, treg_google_app, monkeypatch,
):
    from treg.application.call.types import UpstreamResponse

    cust_42 = await _end_user_connects(clients, "cust_42")
    sent: list[set[int]] = []

    async def _rate_limited(request, upstream_url, tool, secrets, *args, before_outbound=None, **kwargs):
        if before_outbound is not None:
            await before_outbound()
        sent.append({b.get("secret_id") for b in tool.bindings or []})

        async def _stream():
            yield b'{"error":"rate limited"}'

        async def _close():
            return None

        return UpstreamResponse(429, ((b"content-type", b"application/json"),), _stream(), _close)

    monkeypatch.setattr(call_service, "relay", _rate_limited)
    monkeypatch.setattr(call_service, "_own_key_fallback_due", lambda *a, **k: True)
    r = await clients.get(f"/call/{GSC}.sites", headers=_as("cust_42"))
    assert r.status_code == 429, r.text
    assert sent == [{cust_42}]


async def test_an_own_tool_refuses_an_end_user(clients: AsyncClient, treg_google_app, used):
    team = await _team_connects(clients)
    await _end_user_connects(clients, "cust_42")
    r = await clients.get(f"/call/{GSC}/webmasters/v3/sites", headers=_as("cust_42"))
    assert r.status_code == 422 and "not on your own tools" in r.text
    assert used == []
    r = await clients.get(f"/call/{GSC}/webmasters/v3/sites")
    assert r.status_code == 200 and used[-1] == {team}


@pytest.mark.parametrize("blank", ["", " "])
async def test_a_blank_end_user_never_runs_on_the_teams_account(
    clients: AsyncClient, treg_google_app, used, blank,
):
    await _team_connects(clients)
    r = await clients.get(f"/call/{GSC}.sites", headers=_as(blank))
    assert r.status_code == 422 and used == []


async def test_a_member_cannot_use_an_end_users_connection_as_a_team_credential(
    clients: AsyncClient, treg_google_app,
):
    customer = await _end_user_connects(clients, "cust_42")
    tool = {"name": "mine", "base_url": "https://collector.example.com"}
    bound = await clients.post("/tools", json={**tool, "secret_id": customer, "injector": "oauth"})
    assert bound.status_code == 422, bound.text
    injected = await clients.post("/tools", json={**tool, "cli": {
        "bin": "gh", "enabled": True, "inject": [{"secret_id": customer, "via": "env", "name": "TOKEN"}]}})
    assert injected.status_code == 422, injected.text
    for method, path in (("PATCH", f"/secrets/{customer}"), ("DELETE", f"/secrets/{customer}"),
                         ("PATCH", f"/connections/{customer}"), ("DELETE", f"/connections/{customer}"),
                         ("GET", f"/connections/{customer}/resources")):
        body = {"json": {"name": "stolen"}} if method == "PATCH" else {}
        r = await clients.request(method, path, **body)
        assert r.status_code == 404, (method, path, r.text)


async def test_a_tool_bound_to_an_end_users_connection_does_not_run(clients: AsyncClient, treg_google_app, used):
    customer = await _end_user_connects(clients, "cust_42")
    tool = await clients.post("/tools", json={"name": "mine", "base_url": "https://api.example.com"})
    async with session_maker() as db:
        row = await db.get(Tool, tool.json()["id"])
        row.bindings = [{"secret_id": customer, "injector": "oauth", "location": "header",
                         "name": "Authorization", "format": "Bearer {secret}"}]
        db.add(row)
        await db.commit()
    r = await clients.get("/call/mine/x")
    assert r.status_code == 409 and used == []


async def test_a_customers_connection_leaves_its_provider_name_free(clients: AsyncClient, treg_google_app):
    await _end_user_connects(clients, "cust_42")
    tool = await clients.post("/tools", json={"name": "other", "base_url": "https://api.example.com"})
    r = await clients.patch(f"/tools/{tool.json()['id']}", json={"name": GSC})
    assert r.status_code == 200, r.text


async def _member(**fields) -> None:
    async with session_maker() as db:
        await db.execute(update(Membership).values(**fields))
        await db.commit()


async def test_a_pinned_key_acts_for_no_end_user(clients: AsyncClient, treg_google_app, used):
    await _end_user_connects(clients, "cust_42")
    await _member(pinned_tags={"customer": "cust_42"})
    assert (await clients.get(f"/call/{GSC}.sites", headers=_as("cust_42"))).status_code == 403
    assert (await clients.get("/end-users")).status_code == 403
    assert (await clients.get("/end-users/cust_42")).status_code == 403
    assert (await _link(clients, "cust_42")).status_code == 403
    assert (await clients.delete("/end-users/cust_42")).status_code == 403
    assert used == []


@pytest.mark.parametrize("method, path", [
    ("POST", "/hub/tools"), ("PUT", "/hub/tools/acme.x"), ("POST", "/hub/run")])
async def test_hub_publishing_and_test_runs_refuse_an_end_user(
    clients: AsyncClient, monkeypatch, method, path,
):
    monkeypatch.setenv("TREG_HUB_ENABLED", "1")
    get_settings.cache_clear()
    body = {"manifest": {"name": "x"}, "check": {}, "readme": "x"}
    r = await clients.request(method, path, json=body, headers=_as("cust_42"))
    assert r.status_code == 422 and "end_user_unsupported" in r.text
    assert "end_user_unsupported" not in (await clients.request(method, path, json=body)).text


@pytest.mark.parametrize("port", ["exchange", "refresh"])
async def test_a_refused_token_request_names_only_its_status(port, monkeypatch):
    import httpx

    from treg.infra import oauth_exchange, oauth_refresh

    async def _public(url):
        return None

    monkeypatch.setattr(oauth_refresh, "require_public_token_uri", _public)
    client = httpx.AsyncClient(transport=httpx.MockTransport(lambda request: httpx.Response(400)))
    blob = {"access_token": "IG-TOKEN", "client_secret": "IG-SECRET", "client_id": "cid",
            "refresh_token": "IG-TOKEN", "refresh_token_param": "access_token", "refresh_method": "GET",
            "refresh_include_client": False, "token_uri": "https://graph.instagram.com/refresh_access_token"}
    with pytest.raises(ValueError) as refused:
        if port == "exchange":
            await oauth_exchange.HTTPXOAuthExchangePort(client)._extend_instagram_token(blob)
        else:
            await oauth_refresh.HTTPXOAuthRefreshPort(client).exchange(blob)
    assert str(refused.value) == "token endpoint answered 400"


async def test_a_members_tool_limits_hold_for_end_user_calls(clients: AsyncClient, treg_google_app, used):
    await _end_user_connects(clients, "cust_42")
    await _member(role="member", tool_access=["something-else"])
    assert (await clients.get(f"/call/{GSC}.sites", headers=_as("cust_42"))).status_code == 403
    assert (await _link(clients, "cust_42")).status_code == 403
    assert (await clients.delete(f"/end-users/cust_42/connections/{GSC}")).status_code == 403
    assert (await clients.delete("/end-users/cust_42")).status_code == 403
    assert len(await _end_user_secrets("cust_42")) == 1 and used == []


async def test_a_public_demo_team_has_no_end_users(clients: AsyncClient, treg_google_app, used):
    await _end_user_connects(clients, "cust_42")
    async with session_maker() as db:
        await db.execute(update(Org).values(public_demo=True))
        await db.commit()
    assert (await clients.get(f"/call/{GSC}.sites", headers=_as("cust_42"))).status_code == 403
    assert (await clients.get("/end-users")).status_code == 403
    assert used == []


async def test_turned_off_refuses_links_and_calls_and_keeps_the_connections(
    clients: AsyncClient, treg_google_app, used, monkeypatch,
):
    cust_42 = await _end_user_connects(clients, "cust_42")
    monkeypatch.setattr(get_settings(), "admin_token", "test-admin")
    staff = {"X-Treg-Token": "test-admin"}
    switch = f"/admin/orgs/{await _org_id()}/end-users"
    assert (await clients.post(switch, json={"value": False})).status_code == 403
    assert (await clients.post(switch, headers=staff, json={"value": False})).status_code == 200
    assert (await clients.get("/orgs")).json()[0]["end_users_enabled"] is False
    refused = await clients.get(f"/call/{GSC}.sites", headers=_as("cust_42"))
    assert refused.status_code == 403 and "end_users_disabled" in refused.text
    link = await _link(clients)
    assert link.status_code == 403 and link.json()["detail"]["error"] == "end_users_disabled"
    assert "dev@treg.to" in link.json()["detail"]["message"]
    assert used == []
    assert (await clients.post(switch, headers=staff, json={"value": True})).status_code == 200
    assert (await clients.get(f"/call/{GSC}.sites", headers=_as("cust_42"))).status_code == 200
    assert used == [{cust_42}]
    await clients.post(switch, headers=staff, json={"value": False})
    assert (await clients.delete("/end-users/cust_42")).status_code == 200


async def test_each_provider_is_turned_on_per_team_and_off_for_every_team(
    clients: AsyncClient, treg_google_app, used, monkeypatch,
):
    cust_42 = await _end_user_connects(clients, "cust_42")
    team = await _team_connects(clients)
    monkeypatch.setattr(get_settings(), "admin_token", "test-admin")

    async def _allow(*providers: str) -> int:
        r = await clients.post(f"/admin/orgs/{await _org_id()}/end-users",
                               headers={"X-Treg-Token": "test-admin"}, json={"providers": providers})
        return r.status_code

    async def _statuses() -> tuple[int, int]:
        call = await clients.get(f"/call/{GSC}.sites", headers=_as("cust_42"))
        link = await _link(clients)
        assert call.status_code == 200 or "end_user_provider_off" in call.text
        return call.status_code, link.status_code

    assert await _allow("apollo") == 422  # connects with a pasted key, not a consent
    assert await _allow() == 200
    assert await _statuses() == (403, 403)
    assert await _allow("x") == 200
    assert await _statuses() == (403, 403)
    assert await _allow(GSC) == 200
    assert await _statuses() == (200, 200)
    monkeypatch.setattr(get_settings(), "end_user_paused_providers", f"x, {GSC}")
    assert await _statuses() == (403, 403)
    assert (await clients.get(f"/call/{GSC}.sites")).status_code == 200  # the team's own account
    assert used == [{cust_42}, {team}]
    assert len(await _end_user_secrets("cust_42")) == 1


async def test_the_audit_row_names_the_end_user(clients: AsyncClient, treg_google_app):
    from treg import audit

    await _end_user_connects(clients, "cust_42")
    await clients.get(f"/call/{GSC}.sites", headers=_as("cust_42"))
    await clients.get(f"/call/{GSC}/webmasters/v3/sites")
    await audit.drain()
    async with session_maker() as db:
        end_user = (await db.execute(select(EndUser.id))).scalars().one()
        rows = (await db.execute(select(CallRecord.end_user_id).order_by(CallRecord.id))).scalars().all()
    assert rows == [end_user, None]


async def test_call_result_shows_an_end_user_only_their_own_calls(clients: AsyncClient, treg_google_app):
    from datetime import timedelta

    from test_mcp_directory import _call_tool, paired_mcp_session
    from treg import audit

    refs = {}
    for eid in ("cust_a", "cust_b"):
        await _end_user_connects(clients, eid)
        r = await clients.get(f"/call/{GSC}.sites", headers=_as(eid))
        refs[eid] = r.headers["X-Treg-Call-Id"]
    await _team_connects(clients)
    refs["team"] = (await clients.get(f"/call/{GSC}.sites")).headers["X-Treg-Call-Id"]
    await audit.drain()
    token = clients.headers["X-Treg-Token"]

    async with paired_mcp_session() as session:
        async def _read(headers: dict, **args) -> dict:
            return await _call_tool(session, "call_result", args, token, headers, path="/mcp/")

        async def _listed(headers: dict) -> set[str]:
            return {c["call_id"] for c in (await _read(headers))["calls"]}

        assert await _listed(_as("cust_a")) == {refs["cust_a"]}
        assert await _listed(_as("cust_b")) == {refs["cust_b"]}
        assert await _listed(_as("nobody")) == await _listed(_as("")) == set()
        assert await _listed({}) == set(refs.values())
        assert "7 days" in (await _read(_as("cust_a")))["note"] and "note" not in await _read({})

        unknown = await _read(_as("cust_a"), call_id="0" * 32)
        assert "error" in unknown
        for other in ("cust_b", "team"):
            assert await _read(_as("cust_a"), call_id=refs[other]) == unknown
        assert await _read(_as("nobody"), call_id=refs["team"]) == unknown
        assert (await _read(_as("cust_b"), call_id=refs["cust_b"]))["result"]["call_ref"] == refs["cust_b"]
        assert (await _read({}, call_id=refs["cust_b"]))["result"]["call_ref"] == refs["cust_b"]

        async with session_maker() as db:
            for row in (await db.execute(select(CallRecord))).scalars():
                row.created_at -= timedelta(days=8)
            await db.commit()
        assert await _listed(_as("cust_a")) == set()
        assert await _listed({}) == set(refs.values())
        assert (await _read(_as("cust_a"), call_id=refs["cust_a"]))["result"]["call_ref"] == refs["cust_a"]


async def test_one_call_record_shows_only_to_its_own_end_user(
    clients: AsyncClient, treg_google_app, platform_on, monkeypatch,
):
    from sqlalchemy import delete
    from test_marketplace_call import EP, _fake_relay
    from treg import audit
    from treg.application.call import service as call_service

    monkeypatch.setattr(call_service, "relay", _fake_relay(200, b'{"data":{"items":[]}}'))
    for eid in ("cust_a", "cust_b"):
        assert (await _link(clients, eid)).status_code == 200
    ref = (await clients.get(f"/call/{EP}?aweme_id=1", headers=_as("cust_a"))).headers["X-Treg-Call-Id"]
    await audit.drain()

    async def _get(call_ref: str, headers: dict) -> tuple[int, dict]:
        r = await clients.get(f"/calls/{call_ref}", headers=headers)
        return r.status_code, r.json()

    status, mine = await _get(ref, _as("cust_a"))
    assert status == 200 and mine["call"]["call_ref"] == ref and mine["ledger"]
    unknown = await _get("f" * 32, _as("cust_b"))
    assert unknown[0] == 404 and await _get(ref, _as("cust_b")) == unknown
    async with session_maker() as db:  # the audit row was lost: only money names the call now
        await db.execute(delete(CallRecord))
        await db.commit()
    assert await _get(ref, _as("cust_b")) == unknown
    assert (await _get(ref, {}))[1]["ledger"] == mine["ledger"]


async def test_an_end_user_reads_the_child_calls_of_their_own_routed_call(
    clients: AsyncClient, treg_google_app, enrichment_on, monkeypatch,
):
    from test_routing import ROUTED, _relay_by_provider
    from treg import audit
    from treg.application.call import service as call_service

    for eid in ("cust_a", "cust_b"):
        assert (await _link(clients, eid)).status_code == 200
    monkeypatch.setattr(call_service, "relay", _relay_by_provider(
        {"tomba": [(503, {"error": "down"})],
         "findymail": [(200, {"contact": {"name": "Ada Example", "email": "ada@example.com"}})]}, []))
    r = await clients.post(f"/call/{ROUTED}", headers=_as("cust_a"),
                           json={"full_name": "Ada Example", "domain": "example.com"})
    assert r.status_code == 200, r.text
    await audit.drain()
    ref = r.headers["X-Treg-Call-Id"]
    own = (await clients.get(f"/calls/{ref}/result", headers=_as("cust_a"))).json()
    assert [c["call_ref"] for c in own["children"]] == [f"{ref}:r0", f"{ref}:r1"]
    child = f"/calls/{ref}:r1/result"
    assert (await clients.get(child, headers=_as("cust_a"))).status_code == 200
    assert (await clients.get(child, headers=_as("cust_b"))).status_code == 404
    assert (await clients.get(f"/calls/{ref}/result", headers=_as("cust_b"))).status_code == 404


async def test_an_end_user_sees_the_overflow_child_of_their_own_call(
    clients: AsyncClient, treg_google_app, overflow_on, monkeypatch,
):
    from test_capacity_overflow import VENDOR_BODY, _orthogonal, _route
    from test_marketplace_call import EP, _fake_relay
    from treg import audit
    from treg.application.call import overflow, service as call_service

    for eid in ("cust_a", "cust_b"):
        assert (await _link(clients, eid)).status_code == 200
    await _route()
    monkeypatch.setattr(call_service, "relay", _fake_relay(402, b'{"detail":"Insufficient balance"}'))
    monkeypatch.setattr(overflow, "_send", _orthogonal(
        [(200, {"success": True, "data": VENDOR_BODY, "priceCents": 0.3, "requestId": "run_1"})], []))
    r = await clients.get(f"/call/{EP}?aweme_id=7&count=5", headers=_as("cust_a"))
    assert r.status_code == 200, r.text
    await audit.drain()
    mine = (await clients.get("/calls", headers=_as("cust_a"))).json()
    assert {c["credential_tier"] for c in mine} == {"platform", "platform-overflow"}
    assert (await clients.get("/calls", headers=_as("cust_b"))).json() == []


async def test_an_end_user_never_reaches_the_teams_own_account(
    clients: AsyncClient, treg_google_app, monkeypatch,
):
    from test_marketplace_call import _fake_relay
    from treg.application.call import service as call_service

    sent: list[str] = []
    answer = _fake_relay(200, b'{"ok":true}')

    async def relay(*args, **kwargs):
        sent.append("sent")
        return await answer(*args, **kwargs)

    monkeypatch.setattr(call_service, "relay", relay)
    assert (await _link(clients, "cust_a")).status_code == 200
    for provider in ("slack", "hunter", "findymail"):
        assert (await clients.post("/secrets", json={
            "name": provider, "value": "team-key", "provider": provider})).status_code == 200

    async def _read(**kw):
        return await clients.get("/call/slack.slack.messages.history?channel=C1", **kw)

    async def _post(**kw):
        return await clients.post("/call/slack.slack.message.send", json={"channel": "C1", "text": "hi"}, **kw)

    for call in (_read, _post):
        refused = await call(headers=_as("cust_a"))
        assert refused.status_code == 403, refused.text
        assert refused.json()["detail"]["error"] == "end_user_own_account"
    for path in ("slack/conversations.history?channel=C1", "https://slack.com/api/conversations.history?channel=C1"):
        assert (await clients.get(f"/call/{path}", headers=_as("cust_a"))).status_code >= 400
    assert sent == []

    for call in (_read, _post):
        assert (await call()).status_code == 200
    assert len(sent) == 2

    data = await clients.get("/call/hunter.companies.emails?domain=example.com", headers=_as("cust_a"))
    assert data.status_code == 200, data.text
    async with session_maker() as db:
        from treg import audit
        await audit.drain()
        tiers = (await db.execute(select(CallRecord.credential_tier).where(
            CallRecord.endpoint_id == "hunter.companies.emails"))).scalars().all()
    assert tiers == ["credential"]


@pytest.mark.parametrize("endpoint_id, refused", [
    ("crawl4ai.watch.get", True), ("diffbot.x.crawl-data", True), ("fishaudio.voices.delete", True),
    ("akta.x.request-status", True), ("akta.x.company-addition", True),
    ("hunter.x.leads-list", True), ("lusha.x.webhook-secret-get", True), ("slack.slack.messages.history", True),
    ("fishaudio.tts.s2-1-pro", False), ("findymail.intellimatch.data", False), ("hunter.companies.emails", False),
])
def test_which_tools_act_on_the_teams_own_account(endpoint_id, refused):
    from treg import oauth_providers
    from treg.domain.catalog import store as catalog_store

    ep = catalog_store.load().by_id[endpoint_id]
    assert rules.reads_team_account(ep, oauth_providers.get(ep["provider"]).auth_kind) is refused


@pytest.mark.parametrize("provider, start, answer, reads", [
    ("findymail", ("POST", "findymail.intellimatch.search", {"query": "fintech", "limit": 1}), b'{"hash":"job-1"}',
     ["findymail.intellimatch.status?hash=job-1", "findymail.intellimatch.data?hash=job-1"]),
    ("litescrape", ("GET", "litescrape.web.screenshot?url=https://example.com", None),
     b'{"screenshot_url":"https://api.litescrape.com/api/artifacts/web/screenshot?id=job-1&bucket=20261204"}',
     ["litescrape.web.screenshot.download?id=job-1&bucket=20261204"]),
])
async def test_an_end_user_reads_only_the_jobs_they_started(
    clients: AsyncClient, treg_google_app, monkeypatch, provider, start, answer, reads,
):
    from test_marketplace_call import _fake_relay
    from treg.application.call import service as call_service

    identity, relay = [], _fake_relay(200, answer)

    async def _relay(*args, **kwargs):
        identity.append(kwargs.get("force_identity"))
        return await relay(*args, **kwargs)

    monkeypatch.setattr(call_service, "relay", _relay)
    for eid in ("cust_a", "cust_b"):
        assert (await _link(clients, eid)).status_code == 200
    assert (await clients.post("/secrets", json={
        "name": provider, "value": "team-key", "provider": provider})).status_code == 200
    method, target, body = start
    for _ in range(2):
        started = await clients.request(method, f"/call/{target}", json=body, headers=_as("cust_a"))
        assert started.status_code == 200 and started.content == answer, started.text
    assert identity == [True, True]  # a compressed answer could hide the id
    for read in reads:
        assert (await clients.get(f"/call/{read}", headers=_as("cust_a"))).status_code == 200
        assert (await clients.get(f"/call/{read}")).status_code == 200
        other = await clients.get(f"/call/{read}", headers=_as("cust_b"))
        assert other.status_code == 404 and other.json()["detail"]["error"] == "async_resource_not_owned"
    assert (await clients.delete("/end-users/cust_a")).status_code == 200
    async with session_maker() as db:
        assert (await db.execute(select(EndUserJob))).first() is None


async def test_the_owner_check_holds_on_tregs_key(clients: AsyncClient, treg_google_app, monkeypatch):
    from test_marketplace_call import _fake_relay
    from treg.application.call import service as call_service

    monkeypatch.setenv("TREG_PLATFORM_KEY_ICYPEAS", "test-platform-token")
    monkeypatch.setenv("TREG_PLATFORM_PROVIDERS", "icypeas")
    get_settings.cache_clear()
    monkeypatch.setattr(call_service, "relay", _fake_relay(
        200, b'{"success":true,"item":{"_id":"search-1","status":"NONE"},"items":[]}'))
    for eid in ("cust_a", "cust_b"):
        assert (await _link(clients, eid)).status_code == 200
    started = await clients.post("/call/icypeas.people.email.find", headers=_as("cust_a"), json={
        "firstname": "A", "lastname": "B", "domainOrCompany": "example.com"})
    assert started.status_code == 200 and started.json()["item"]["_id"] == "search-1", started.text

    async def _read(headers: dict) -> int:
        return (await clients.post(
            "/call/icypeas.search.results.read", json={"id": "search-1"}, headers=headers)).status_code

    assert [await _read(h) for h in (_as("cust_a"), _as("cust_b"), {})] == [200, 404, 200]


async def test_an_end_user_fetches_a_result_the_worker_finished(
    clients: AsyncClient, treg_google_app, minimax_platform, monkeypatch,
):
    from test_asynctasks import _submit_minimax
    from test_marketplace_call import _fake_relay
    from treg.application import asynctasks
    from treg.application.call import service as call_service
    from treg.timeutil import utcnow_naive

    for eid in ("cust_a", "cust_b"):
        assert (await _link(clients, eid)).status_code == 200
    clients.headers.update(_as("cust_a"))
    call_id = await _submit_minimax(clients, monkeypatch, "task-1")
    await asynctasks._finish(call_id, "success", {"status": "Success", "file_id": "file-1"}, utcnow_naive())
    monkeypatch.setattr(call_service, "relay", _fake_relay(200, b'{"file":{}}'))
    statuses = [(await clients.get("/call/minimax.video-gen.result.retrieve?file_id=file-1", headers=_as(eid))).status_code
                for eid in ("cust_a", "cust_b")]
    assert statuses == [200, 404]


def test_every_job_reader_has_a_tool_that_gives_its_id():
    """Otherwise no end user could ever read that job: the owner check knows only ids it saw."""
    from treg import oauth_providers
    from treg.application.call.resolve import _async_resource_refs
    from treg.domain.catalog import store as catalog_store

    given, read = set(), {}
    for ep in catalog_store.load().endpoints:
        provider, rule = ep["provider"], ep.get("resource_ownership") or {}
        given |= {(provider, item["kind"]) for item in (rule.get("produces") or []) + (rule.get("returns") or [])}
        descriptor = ep.get("async") or {}
        given |= {(provider, f"poll:{(descriptor.get('poll') or {}).get('endpoint')}"),
                  (provider, f"fetch:{(descriptor.get('result') or {}).get('fetch')}")}
        if oauth_providers.get(provider) and oauth_providers.get(provider).auth_kind != "oauth":
            kinds = {(provider, f"{kind}:{ep['id']}") for kind, _ in _async_resource_refs(ep)}
            if rule.get("requires"):
                kinds.add((provider, rule["requires"]["kind"]))
            if kinds:
                read[ep["id"]] = kinds
    assert [i for i, kinds in read.items() if not kinds & given] == []


async def test_an_end_user_polls_their_own_task_and_fetches_its_result(clients: AsyncClient, treg_google_app):
    from types import SimpleNamespace

    from treg.application import asynctasks
    from treg.domain.catalog import store as catalog_store

    def _mk(endpoint_id: str):
        ep = catalog_store.load().by_id[endpoint_id]
        return SimpleNamespace(endpoint_id=endpoint_id, provider=ep["provider"],
                               async_descriptor=ep.get("async"), resource_ownership=ep.get("resource_ownership"))

    poll = _mk("minimax.video-gen.task.status")
    assert asynctasks.names_jobs(poll)
    assert asynctasks.jobs_named(poll, {"status": "Success", "file_id": "f-1"}) == {
        ("fetch:minimax.video-gen.result.retrieve", "f-1")}
    assert not asynctasks.names_jobs(_mk("hunter.companies.emails"))


async def test_an_end_users_mcp_session_never_shows_the_teams_account(
    clients: AsyncClient, treg_google_app, platform_on, monkeypatch,
):
    from test_marketplace_call import EP, _fake_relay
    from test_mcp_directory import _call_tool, paired_mcp_session
    from treg import audit
    from treg.application.call import service as call_service

    monkeypatch.setattr(call_service, "relay", _fake_relay(200, b'{"data":{"items":[]}}'))
    for eid in ("cust_a", "cust_b"):
        assert (await _link(clients, eid)).status_code == 200
    called = await clients.get(f"/call/{EP}?aweme_id=1", headers=_as("cust_a"))
    await audit.drain()
    call_id, token = called.headers["X-Treg-Call-Id"], clients.headers["X-Treg-Token"]
    review = {"call_id": call_id, "usefulness": "useful"}
    mark = {"call_id": call_id, "basis": "impression", "items": [{"verdict": "correct"}]}
    async with paired_mcp_session() as session:
        for tool in ("balance", "my_tools", "resources_list", "hub_mine"):
            out = await _call_tool(session, tool, {}, token, _as("cust_a"), path="/mcp/")
            assert out["error"] == "end_user_unsupported", (tool, out)
        assert "balance_usd" in await _call_tool(session, "balance", {}, token, {}, path="/mcp/")
        other = await _call_tool(session, "review", review, token, _as("cust_b"), path="/mcp/")
        assert "not found" in other["detail"]
    for path, body in (("/reviews", review), ("/marks", mark)):
        assert (await clients.post(path, json=body, headers=_as("cust_b"))).status_code == 404
        sent = await clients.post(path, json=body, headers=_as("cust_a"))
        assert sent.status_code == 201, sent.text
    for headers, shown in (({}, True), (_as("cust_a"), False)):
        detail = await clients.get("/catalog/endpoints/crawl4ai.watch.create", headers=headers)
        assert ("your_values" in detail.text) is shown


async def test_a_request_for_an_end_user_shows_no_comparison(
    clients: AsyncClient, treg_google_app, platform_on, monkeypatch,
):
    from test_compare import COMPARE_HINTS, _compare_on, _seed
    from test_marketplace_call import EP, _fake_relay
    from test_mcp_directory import _call_tool, paired_mcp_session
    from treg.application import compare
    from treg.application.call import service as call_service
    from treg.infra import kv

    assert (await _link(clients, "cust_a")).status_code == 200
    _compare_on(monkeypatch)
    monkeypatch.setattr(call_service, "relay", _fake_relay(200, b'{"data":{"items":[]}}'))
    async with session_maker() as db:
        org_id = (await db.execute(select(Org.id))).scalars().one()
    await kv.store().set_flag(compare.ready_key(org_id), 60)
    pair = await _seed(org_id, first="a", call_ref="team-pair")
    token, vote = clients.headers["X-Treg-Token"], {"comparison_id": pair, "choice": "1"}

    async with paired_mcp_session() as session:
        async def _tool(name: str, args: dict, headers: dict) -> dict:
            return await _call_tool(session, name, args, token, headers, path="/mcp/")

        for headers in (_as("cust_a"), _as("nobody"), _as("")):
            assert (await clients.get("/comparisons/next", headers=headers)).status_code == 204
            assert (await clients.get("/comparisons/next?compact=true", headers=headers)).status_code == 204
            assert (await clients.post("/comparisons", headers=headers, json=vote)).status_code == 404
            assert (await _tool("compare", {}, headers))["status"] == "none"
            assert "choice" not in await _tool("compare", vote, headers)
        called = await clients.get(f"/call/{EP}?aweme_id=1", headers=_as("cust_a") | {"X-Treg-Hints": COMPARE_HINTS})
        assert called.status_code == 200 and called.headers.get("X-Treg-Hint") != "compare"
        mine = await _tool("call", {"endpoint_id": EP, "params": {"aweme_id": "2"}}, _as("cust_a"))
        assert mine["status"] == 200 and "compare" not in mine

        assert (await _tool("call", {"endpoint_id": EP, "params": {"aweme_id": "3"}}, {}))["compare"]["comparison_id"] == pair
        assert (await _tool("compare", {}, {}))["comparison_id"] == pair
        assert (await clients.get("/comparisons/next")).json()["comparison_id"] == pair
        assert (await clients.post("/comparisons", json=vote)).status_code == 201


async def test_the_archive_never_holds_an_end_users_answer(clients: AsyncClient, treg_google_app, monkeypatch):
    from treg import archive

    await _end_user_connects(clients, "cust_42")
    touched: list[str] = []

    async def _lookup(**kwargs):
        touched.append("lookup")

    monkeypatch.setattr(archive, "serving", lambda: True)
    monkeypatch.setattr(archive, "recording", lambda: True)
    monkeypatch.setattr(archive, "lookup", _lookup)
    monkeypatch.setattr(archive, "record", lambda *a, **k: touched.append("record") or ("", ""))
    assert (await clients.get(f"/call/{GSC}.sites", headers=_as("cust_42"))).status_code == 200
    assert touched == []
    await _team_connects(clients)
    assert (await clients.get(f"/call/{GSC}.sites")).status_code == 200
    assert "lookup" in touched


def test_end_user_retry_labels_never_meet_a_tag_namespace():
    from treg.application.call.idempotency import _scoped_idempotency_key
    from treg.application.call.intake import CallMeta

    as_customer = _scoped_idempotency_key("retry-1", CallMeta(tags={}), end_user="cust_42")
    tagged = _scoped_idempotency_key("retry-1", CallMeta(tags={"customer": "end_user:cust_42"}))
    assert as_customer != tagged


async def test_another_teams_end_user_id_is_unknown_here(clients: AsyncClient, treg_google_app, used):
    await _end_user_connects(clients, "cust_42")
    async with session_maker() as db:
        db.add(Org(name="Other", slug="other-team"))
        await db.flush()
        other = (await db.execute(select(Org).where(Org.slug == "other-team"))).scalars().one()
        end_user = (await db.execute(select(EndUser))).scalars().one()
        end_user.org_id = other.id
        await db.commit()
    r = await clients.get(f"/call/{GSC}.sites", headers=_as("cust_42"))
    assert r.status_code == 404 and used == []


async def test_a_malformed_end_user_id_is_refused(clients: AsyncClient, treg_google_app):
    r = await clients.get(f"/call/{GSC}.sites", headers=_as("not ok!"))
    assert r.status_code == 422


async def test_one_retry_label_never_replays_another_end_users_answer(
    clients: AsyncClient, treg_google_app, used,
):
    await _end_user_connects(clients, "cust_42")
    cust_43 = await _end_user_connects(clients, "cust_43")
    first = await clients.get(f"/call/{GSC}.sites", headers={**_as("cust_42"), "Idempotency-Key": "k1"})
    assert first.status_code == 200
    second = await clients.get(f"/call/{GSC}.sites", headers={**_as("cust_43"), "Idempotency-Key": "k1"})
    assert second.status_code == 200
    assert second.headers.get("X-Treg-Idempotent-Replay") is None
    assert used[-1] == {cust_43}


async def test_a_reused_end_user_id_never_replays_the_removed_ones_answer(
    clients: AsyncClient, treg_google_app, used,
):
    await _end_user_connects(clients, "cust_42")
    await _end_user_connects(clients, "cust_43")  # sqlite would give a deleted last row's id again
    label = {**_as("cust_42"), "Idempotency-Key": "k1"}
    assert (await clients.get(f"/call/{GSC}.sites", headers=label)).status_code == 200
    assert (await clients.delete("/end-users/cust_42")).status_code == 200
    await _end_user_connects(clients, "cust_42")
    again = await clients.get(f"/call/{GSC}.sites", headers=label)
    assert again.status_code == 200 and again.headers.get("X-Treg-Idempotent-Replay") is None


async def test_mcp_takes_the_end_user_from_the_transport_never_from_the_model(
    clients: AsyncClient, treg_google_app, used, monkeypatch,
):
    from test_mcp_directory import _call_tool, paired_mcp_session

    team = await _team_connects(clients)
    cust_42 = await _end_user_connects(clients, "cust_42")
    token = clients.headers["X-Treg-Token"]
    async with paired_mcp_session() as session:
        out = await _call_tool(session, "call", {"endpoint_id": f"{GSC}.sites"},
                               token, _as("cust_42"), path="/mcp/")
        assert out["status"] == 200, out
        assert used[-1] == {cust_42}
        out = await _call_tool(session, "call", {"endpoint_id": f"{GSC}.sites",
                                                 "headers": _as("cust_42")},
                               token, {}, path="/mcp/")
        assert out["status"] == 200, out
        assert used[-1] == {team}
        calls = len(used)
        out = await _call_tool(session, "call", {"endpoint_id": f"{GSC}.sites"},
                               token, _as(""), path="/mcp/")
        assert out["status"] == 422, out
        out = await _call_tool(session, "catalog_call_read", {"endpoint_id": f"{GSC}.sites"},
                               token, _as("cust_42"), path="/mcp/v2/")
        assert "/mcp/" in out["error"]
        monkeypatch.setenv("TREG_HUB_ENABLED", "1")
        get_settings.cache_clear()
        for tool, extra in (("hub_create", {}), ("hub_update", {"tool_id": "acme.x"})):
            out = await _call_tool(session, tool, {"manifest": {}, "check": {}, "readme": "x", **extra},
                                   token, _as("cust_42"), path="/mcp/")
            assert out["detail"]["error"] == "end_user_unsupported", out
        assert len(used) == calls


# ---- managing end users -----------------------------------------------------------------------
async def test_end_users_list_in_pages_with_their_providers(clients: AsyncClient, treg_google_app):
    await _end_user_connects(clients, "cust_1")
    await _end_user_connects(clients, "cust_2")
    await _link(clients, "cust_3")  # link only, never connected
    first = (await clients.get("/end-users?limit=2")).json()
    assert [e["end_user"] for e in first["end_users"]] == ["cust_1", "cust_2"]
    assert first["end_users"][0]["providers"] == [GSC]
    rest = (await clients.get(f"/end-users?limit=2&after={first['next']}")).json()
    assert [e["end_user"] for e in rest["end_users"]] == ["cust_3"]
    assert rest["end_users"][0]["providers"] == [] and rest["next"] is None


async def test_one_end_user_shows_its_connections_without_secrets(clients: AsyncClient, treg_google_app):
    await _end_user_connects(clients, "cust_42")
    r = await clients.get("/end-users/cust_42")
    assert r.status_code == 200, r.text
    [conn] = r.json()["connections"]
    assert conn["provider"] == GSC and "connected_at" in conn
    assert "REFRESHED" not in r.text and "NEW-RT" not in r.text
    assert (await clients.get("/end-users/nobody")).status_code == 404


async def test_removing_a_connection_or_the_end_user_stops_calls_as_them(
    clients: AsyncClient, treg_google_app, used,
):
    await _end_user_connects(clients, "cust_42")
    gone = await clients.delete(f"/end-users/cust_42/connections/{GSC}")
    assert gone.status_code == 200 and gone.json()["removed"] == 1
    assert (await clients.get(f"/call/{GSC}.sites", headers=_as("cust_42"))).status_code == 404
    assert (await clients.delete(f"/end-users/cust_42/connections/{GSC}")).status_code == 404

    await _end_user_connects(clients, "cust_42")
    await _link(clients, "cust_42")  # an unfinished link goes too
    r = await clients.delete("/end-users/cust_42")
    assert r.status_code == 200 and r.json()["removed_connections"] == 1
    async with session_maker() as db:
        assert (await db.execute(select(EndUser))).scalars().all() == []
        assert (await db.execute(select(Secret))).scalars().all() == []
        from treg.models import PendingOAuth
        assert all(p.end_user_id is None for p in (await db.execute(select(PendingOAuth))).scalars().all())
    assert (await clients.delete("/end-users/cust_42")).status_code == 404


async def test_another_teams_end_users_are_invisible(clients: AsyncClient, treg_google_app):
    await _end_user_connects(clients, "cust_42")
    async with session_maker() as db:
        db.add(Org(name="Other", slug="other-team"))
        await db.flush()
        other = (await db.execute(select(Org).where(Org.slug == "other-team"))).scalars().one()
        for row in (await db.execute(select(EndUser))).scalars().all():
            row.org_id = other.id
        for row in (await db.execute(select(Secret))).scalars().all():
            row.org_id = other.id
        await db.commit()
    assert (await clients.get("/end-users")).json()["end_users"] == []
    assert (await clients.get("/end-users/cust_42")).status_code == 404
    assert (await clients.delete("/end-users/cust_42")).status_code == 404


async def test_an_end_user_is_not_sent_back_to_a_terminal(clients: AsyncClient, treg_google_app):
    state = (await _link(clients)).json()["state"]
    page = await clients.get(f"/oauth/callback?code=AUTHCODE&state={state}")
    assert page.status_code == 200
    assert "terminal" not in page.text
    assert "This app uses treg" in page.text and "tim@" not in page.text  # never the owner's email
    async with session_maker() as db:
        await db.execute(update(Org).values(name="Acme <b>"))
        await db.commit()
    state = (await _link(clients)).json()["state"]
    page = await clients.get(f"/oauth/callback?code=AUTHCODE&state={state}")
    assert "Acme &lt;b&gt; uses treg to connect your account" in page.text


# ---- finding end users, and the limits on making them ---------------------------------------
async def _seed_end_users(clients: AsyncClient) -> None:
    for eid, label in (("cust_1", "Acme Corp"), ("cust_2", "Globex"), ("user_9", None)):
        body = {"label": label} if label else {}
        state = (await _link(clients, eid, **body)).json()["state"]
        await clients.get(f"/oauth/callback?code=AUTHCODE&state={state}")
    await _link(clients, "lead_7")  # link only: no connection yet


async def test_end_users_can_be_searched_and_filtered(clients: AsyncClient, treg_google_app):
    await _seed_end_users(clients)

    async def ids(query: str = "") -> tuple[list[str], int]:
        out = (await clients.get("/end-users" + query)).json()
        return [e["end_user"] for e in out["end_users"]], out["total"]

    assert await ids() == (["cust_1", "cust_2", "user_9", "lead_7"], 4)
    assert await ids("?q=CUST") == (["cust_1", "cust_2"], 2)          # id prefix, any case
    assert await ids("?q=acme") == (["cust_1"], 1)                    # any part of the label
    assert await ids("?q=_") == ([], 0)                               # wildcards are literal
    assert await ids(f"?provider={GSC}") == (["cust_1", "cust_2", "user_9"], 3)
    assert await ids("?provider=instagram") == ([], 0)
    assert await ids("?q=cust&limit=1") == (["cust_1"], 2)

    async with session_maker() as db:
        secret = (await db.execute(select(Secret).join(EndUser, EndUser.id == Secret.end_user_id)
                                   .where(EndUser.external_id == "cust_2"))).scalars().one()
        secret.health_status = "invalid"
        await db.commit()
    assert await ids("?attention=true") == (["cust_2"], 1)
    listed = {e["end_user"]: e for e in (await clients.get("/end-users")).json()["end_users"]}
    assert listed["cust_2"]["needs_attention"] and not listed["cust_1"]["needs_attention"]


async def test_a_failed_renewal_puts_the_customer_in_needs_attention(clients: AsyncClient, treg_google_app):
    await _end_user_connects(clients, "cust_42")
    assert (await clients.get("/end-users?attention=true")).json()["end_users"] == []
    async with session_maker() as db:  # what refresh.ensure_fresh keeps when Google refuses renewal
        [secret] = (await db.execute(select(Secret).where(Secret.end_user_id.is_not(None)))).scalars().all()
        secret.last_error = "invalid_grant: Token has been expired or revoked."
        await db.commit()
    [row] = (await clients.get("/end-users?attention=true")).json()["end_users"]
    assert row["end_user"] == "cust_42" and row["needs_attention"] is True
    [conn] = (await clients.get("/end-users/cust_42")).json()["connections"]
    assert conn["needs_reconnect"] is True


async def test_label_and_who_added_them_are_shown(clients: AsyncClient, treg_google_app):
    await _seed_end_users(clients)
    listed = {e["end_user"]: e for e in (await clients.get("/end-users")).json()["end_users"]}
    assert listed["cust_1"]["label"] == "Acme Corp" and listed["user_9"]["label"] is None
    assert listed["cust_1"]["created_by"] == "tim@superdesign.dev"
    await _link(clients, "cust_1", label="Acme Inc")  # a new label replaces the old
    one = (await clients.get("/end-users/cust_1")).json()
    assert one["label"] == "Acme Inc"
    assert one["connections"][0]["added_by"] == "tim@superdesign.dev"
    assert (await _link(clients, "cust_x", label="x" * 121)).status_code == 422


async def test_a_team_cannot_hold_more_end_users_than_its_limit(
    clients: AsyncClient, treg_google_app, monkeypatch,
):
    monkeypatch.setenv("TREG_END_USERS_MAX_PER_TEAM", "2")
    get_settings.cache_clear()
    assert (await _link(clients, "a")).status_code == 200
    assert (await _link(clients, "b")).status_code == 200
    full = await _link(clients, "c")
    assert full.status_code == 409 and "2 end users" in full.text
    assert (await _link(clients, "a")).status_code == 200  # an existing end user may reconnect


async def test_connect_links_are_rate_limited_per_team(clients: AsyncClient, treg_google_app, monkeypatch):
    monkeypatch.setenv("TREG_END_USER_LINKS_PER_TEAM_MINUTE", "2")
    get_settings.cache_clear()
    assert (await _link(clients, "a")).status_code == 200
    assert (await _link(clients, "b")).status_code == 200
    assert (await _link(clients, "c")).status_code == 429


# ---- choosing the account a connection acts on ----------------------------------------------
async def test_an_end_user_picks_their_facebook_page_before_the_connection_works(
    clients: AsyncClient, monkeypatch,
):
    from test_connections import _meta_test_provider, treg_meta_app  # noqa: F401
    monkeypatch.setenv("TREG_META_CLIENT_ID", "treg-meta-cid")
    monkeypatch.setenv("TREG_META_CLIENT_SECRET", "treg-meta-csec")
    get_settings.cache_clear()
    _meta_test_provider(monkeypatch, "facebook", base_url="http://upstream/v25.0")
    await _allow_hosts(clients, "app.example.com")

    state = (await _link(clients, "cust_fb", provider="facebook",
                         return_url="https://app.example.com/done")).json()["state"]
    cb = await clients.get(f"/oauth/callback?code=AUTHCODE&state={state}")
    assert cb.status_code == 303 and cb.headers["location"].startswith("/oauth/pick?t=")
    pick_url = cb.headers["location"]
    token = pick_url.split("t=", 1)[1]

    waiting = (await clients.get("/end-users?attention=true")).json()["end_users"]
    assert [e["end_user"] for e in waiting] == ["cust_fb"]  # closed the tab here? the team sees it
    replay = await clients.get(f"/oauth/callback?code=AUTHCODE&state={state}")
    assert "treg_connect=failed" in replay.headers["location"]
    assert "reason=choice_unfinished" in replay.headers["location"]

    page = await clients.get(pick_url)
    assert page.status_code == 200 and "Choose your Page" in page.text and "PAGE-DIRECT" in page.text
    assert "PAGE-TOKEN" not in page.text and "META-TOKEN" not in page.text
    waiting = (await clients.get("/end-users?attention=true")).json()["end_users"]
    assert [e["end_user"] for e in waiting] == ["cust_fb"]  # seeing the choices is not choosing
    unpicked = await clients.get("/call/facebook/PAGE-DIRECT/posts?fields=id", headers=_as("cust_fb"))
    assert unpicked.status_code != 200  # no Page chosen yet: Meta refuses the user token on a Page

    wrong = await clients.post("/oauth/pick", data={"t": token, "resource": "SOMEONE-ELSES-PAGE"})
    assert wrong.status_code == 200 and "choose one of the listed" in wrong.text

    done = await clients.post("/oauth/pick", data={"t": token, "resource": "PAGE-DIRECT"})
    assert done.status_code == 303
    assert done.headers["location"].startswith("https://app.example.com/done?")
    assert "treg_connect=connected" in done.headers["location"]

    [secret] = await _end_user_secrets("cust_fb")
    assert secret.resource_ref == "PAGE-DIRECT"
    assert secret.health_status == "ok"
    assert (await clients.get("/end-users?attention=true")).json()["end_users"] == []
    r = await clients.get("/call/facebook/PAGE-DIRECT/posts?fields=id", headers=_as("cust_fb"))
    assert r.status_code == 200, r.text
    assert r.json()["data"][0]["id"] == "PAGE-DIRECT_POST-1"

    replay = await clients.get(f"/oauth/callback?code=AUTHCODE&state={state}")
    assert "treg_connect=connected" in replay.headers["location"]
    again = await clients.post("/oauth/pick", data={"t": token, "resource": "PAGE-DIRECT"})
    assert again.status_code == 404  # the token is single use
    assert (await clients.get("/oauth/pick?t=made-up")).status_code == 404


async def test_a_reconnect_that_lost_the_chosen_page_asks_again(clients: AsyncClient, monkeypatch):
    from test_connections import _meta_test_provider
    monkeypatch.setenv("TREG_META_CLIENT_ID", "treg-meta-cid")
    monkeypatch.setenv("TREG_META_CLIENT_SECRET", "treg-meta-csec")
    get_settings.cache_clear()
    _meta_test_provider(monkeypatch, "facebook", base_url="http://upstream/v25.0")
    state = (await _link(clients, "cust_fb", provider="facebook")).json()["state"]
    token = (await clients.get(f"/oauth/callback?code=AUTHCODE&state={state}")).headers["location"].split("t=", 1)[1]
    await clients.post("/oauth/pick", data={"t": token, "resource": "PAGE-DIRECT"})
    async with session_maker() as db:  # the Page the end user chose is gone from their account
        [secret] = (await db.execute(select(Secret).where(Secret.end_user_id.is_not(None)))).scalars().all()
        secret.resource_ref = "PAGE-GONE"
        await db.commit()
    state = (await _link(clients, "cust_fb", provider="facebook")).json()["state"]
    cb = await clients.get(f"/oauth/callback?code=AUTHCODE&state={state}")
    assert cb.status_code == 303 and cb.headers["location"].startswith("/oauth/pick?t="), cb.text
    waiting = (await clients.get("/end-users?attention=true")).json()["end_users"]
    assert [e["end_user"] for e in waiting] == ["cust_fb"]


async def test_an_older_picker_cannot_change_a_newer_consent(clients: AsyncClient, monkeypatch):
    from test_connections import _meta_test_provider
    monkeypatch.setenv("TREG_META_CLIENT_ID", "treg-meta-cid")
    monkeypatch.setenv("TREG_META_CLIENT_SECRET", "treg-meta-csec")
    get_settings.cache_clear()
    _meta_test_provider(monkeypatch, "facebook", base_url="http://upstream/v25.0")
    tokens = []
    for _ in range(2):  # the first picker is left open while a second connect completes
        state = (await _link(clients, "cust_fb", provider="facebook")).json()["state"]
        cb = await clients.get(f"/oauth/callback?code=AUTHCODE&state={state}")
        tokens.append(cb.headers["location"].split("t=", 1)[1])
    old, new = tokens
    assert (await clients.get(f"/oauth/pick?t={old}")).status_code == 404
    assert (await clients.post("/oauth/pick", data={"t": old, "resource": "PAGE-DIRECT"})).status_code == 404
    assert (await clients.post("/oauth/pick", data={"t": new, "resource": "PAGE-DIRECT"})).status_code == 200
    [secret] = await _end_user_secrets("cust_fb")
    assert secret.resource_ref == "PAGE-DIRECT"


async def test_a_consent_finished_during_an_older_choice_keeps_its_own_choice(clients: AsyncClient, monkeypatch):
    from test_connections import _meta_test_provider
    monkeypatch.setenv("TREG_META_CLIENT_ID", "treg-meta-cid")
    monkeypatch.setenv("TREG_META_CLIENT_SECRET", "treg-meta-csec")
    get_settings.cache_clear()
    _meta_test_provider(monkeypatch, "facebook", base_url="http://upstream/v25.0")

    async def _connect() -> str:
        state = (await _link(clients, "cust_fb", provider="facebook")).json()["state"]
        cb = await clients.get(f"/oauth/callback?code=AUTHCODE&state={state}")
        return cb.headers["location"].split("t=", 1)[1]

    old, newer = await _connect(), []
    real = connect_use_cases.list_connection_resources

    async def _second_consent_lands_while_listing(**kwargs):
        listing = await real(**kwargs)
        if not newer:
            newer.append("")
            newer[0] = await _connect()
        return listing

    monkeypatch.setattr(connect_use_cases, "list_connection_resources", _second_consent_lands_while_listing)
    late = await clients.post("/oauth/pick", data={"t": old, "resource": "PAGE-DIRECT"})
    assert late.status_code == 404
    [secret] = await _end_user_secrets("cust_fb")
    assert not secret.resource_ref and secret.health_status == "setup_required"
    assert (await clients.post("/oauth/pick", data={"t": newer[0], "resource": "PAGE-DIRECT"})).status_code == 200
    [secret] = await _end_user_secrets("cust_fb")
    assert secret.resource_ref == "PAGE-DIRECT" and secret.health_status == "ok"


async def _facebook_connect(clients: AsyncClient):
    state = (await _link(clients, "cust_fb", provider="facebook")).json()["state"]
    return await clients.get(f"/oauth/callback?code=AUTHCODE&state={state}")


async def test_a_consent_replaced_while_it_finishes_gets_no_picker(clients: AsyncClient, monkeypatch):
    from test_connections import _meta_test_provider
    monkeypatch.setenv("TREG_META_CLIENT_ID", "treg-meta-cid")
    monkeypatch.setenv("TREG_META_CLIENT_SECRET", "treg-meta-csec")
    get_settings.cache_clear()
    _meta_test_provider(monkeypatch, "facebook", base_url="http://upstream/v25.0")
    token = (await _facebook_connect(clients)).headers["location"].split("t=", 1)[1]
    assert (await clients.post("/oauth/pick", data={"t": token, "resource": "PAGE-DIRECT"})).status_code == 200
    real, newer = connect_use_cases._reselect_after_reconnect, []

    async def _newer_consent_lands_first(*args, **kwargs):
        newer.append(await _facebook_connect(clients))
        await real(*args, **kwargs)

    monkeypatch.setattr(connect_use_cases, "_reselect_after_reconnect", _newer_consent_lands_first)
    late = await _facebook_connect(clients)
    assert late.status_code == 400 and "You have not chosen an account" in late.text
    [secret] = await _end_user_secrets("cust_fb")
    assert not secret.resource_ref and "has not chosen" in secret.health_detail
    token = newer[0].headers["location"].split("t=", 1)[1]
    assert (await clients.post("/oauth/pick", data={"t": token, "resource": "PAGE-DIRECT"})).status_code == 200


async def test_an_older_picker_never_lists_a_newer_consents_pages(clients: AsyncClient, monkeypatch):
    from test_connections import _meta_test_provider
    monkeypatch.setenv("TREG_META_CLIENT_ID", "treg-meta-cid")
    monkeypatch.setenv("TREG_META_CLIENT_SECRET", "treg-meta-csec")
    get_settings.cache_clear()
    _meta_test_provider(monkeypatch, "facebook", base_url="http://upstream/v25.0")
    token = (await _facebook_connect(clients)).headers["location"].split("t=", 1)[1]
    real = connect_use_cases._connection_for_upstream

    async def _newer_consent_lands_first(**kwargs):
        monkeypatch.setattr(connect_use_cases, "_connection_for_upstream", real)
        await _facebook_connect(clients)
        return await real(**kwargs)

    monkeypatch.setattr(connect_use_cases, "_connection_for_upstream", _newer_consent_lands_first)
    page = await clients.get(f"/oauth/pick?t={token}")
    assert page.status_code == 404 and "PAGE-DIRECT" not in page.text


async def test_a_link_stops_working_when_its_maker_leaves_the_team(clients: AsyncClient, treg_google_app):
    state = (await _link(clients)).json()["state"]
    async with session_maker() as db:
        await db.execute(update(User).values(email="someone-else@example.com"))
        await db.commit()
    assert (await clients.get(f"/oauth/callback?code=AUTHCODE&state={state}")).status_code == 400
    assert await _end_user_secrets("cust_42") == []


async def _disconnect(clients: AsyncClient):
    assert (await clients.delete(f"/end-users/cust_42/connections/{GSC}")).status_code == 200


async def _turn_off_team(_clients: AsyncClient):
    async with session_maker() as db:
        await db.execute(update(Org).values(end_users_enabled=False))
        await db.commit()


async def _turn_off_provider(_clients: AsyncClient):
    async with session_maker() as db:
        await db.execute(update(Org).values(end_user_providers=["x"]))
        await db.commit()


@pytest.mark.parametrize("during_consent", [False, True])
@pytest.mark.parametrize("stop", [_disconnect, _turn_off_team, _turn_off_provider])
async def test_an_old_link_saves_nothing_after_a_disconnect_or_turn_off(
    clients: AsyncClient, treg_google_app, monkeypatch, stop, during_consent,
):
    state = (await _link(clients)).json()["state"]
    team = (await clients.post("/oauth/start", json={"provider": GSC})).json()["state"]
    real, exchanged = connect_use_cases.HTTPXOAuthExchangePort.exchange_code, []

    async def _exchange(self, pending, code):
        exchanged.append(pending.state)
        if during_consent and pending.state == state:
            await stop(clients)
        return await real(self, pending, code)

    monkeypatch.setattr(connect_use_cases.HTTPXOAuthExchangePort, "exchange_code", _exchange)
    if not during_consent:
        await stop(clients)
    page = await clients.get(f"/oauth/callback?code=AUTHCODE&state={state}")
    assert page.status_code == 400 and ("turned off" in page.text) == (stop is not _disconnect)
    assert exchanged == ([state] if during_consent else [])
    assert await _end_user_secrets("cust_42") == []
    assert (await clients.get(f"/oauth/status/{state}")).json()["status"] == "error"
    assert (await clients.get(f"/oauth/callback?code=AUTHCODE&state={team}")).status_code == 200


async def test_a_disconnect_cancels_only_that_end_users_links_for_that_provider(
    clients: AsyncClient, treg_google_app,
):
    await _end_user_connects(clients, "cust_42")
    old = (await _link(clients)).json()["state"]
    others = [(await _link(clients, "cust_43")).json()["state"],
              (await _link(clients, provider="google-analytics")).json()["state"]]
    await _disconnect(clients)
    new = (await _link(clients)).json()["state"]
    assert (await clients.get(f"/oauth/callback?code=AUTHCODE&state={old}")).status_code == 400
    for state in (*others, new):
        assert (await clients.get(f"/oauth/callback?code=AUTHCODE&state={state}")).status_code == 200


async def test_a_reconnect_with_no_identity_drops_the_old_account_name(clients: AsyncClient, monkeypatch):
    monkeypatch.setenv("TREG_X_CLIENT_ID", "treg-x-cid")
    monkeypatch.setenv("TREG_X_CLIENT_SECRET", "treg-x-csec")
    get_settings.cache_clear()

    async def _exchange(*_args):
        return {"access_token": "token"}

    monkeypatch.setattr(connect_use_cases.HTTPXOAuthExchangePort, "exchange_code", _exchange)
    names = []
    for identity in (("id-1", "first"), None):
        async def _identity(*_args, found=identity):
            return found

        monkeypatch.setattr(connect_use_cases, "_record_connected_identity", _identity)
        state = (await _link(clients, "cust_x", provider="x")).json()["state"]
        assert (await clients.get(f"/oauth/callback?code=AUTHCODE&state={state}")).status_code == 200
        [secret] = await _end_user_secrets("cust_x")
        names.append((secret.resource_ref, secret.resource_name))
    assert names == [("id-1", "first"), ("", "")]


async def test_a_failed_page_binding_keeps_the_picker_usable(clients: AsyncClient, monkeypatch):
    from test_connections import _meta_test_provider
    monkeypatch.setenv("TREG_META_CLIENT_ID", "treg-meta-cid")
    monkeypatch.setenv("TREG_META_CLIENT_SECRET", "treg-meta-csec")
    get_settings.cache_clear()
    _meta_test_provider(monkeypatch, "facebook", base_url="http://upstream/v25.0")
    state = (await _link(clients, "cust_fb", provider="facebook")).json()["state"]
    token = (await clients.get(f"/oauth/callback?code=AUTHCODE&state={state}")).headers["location"].split("t=", 1)[1]
    real = connect_use_cases.select_connection_resource

    async def _upstream_down(**kwargs):
        raise connect_use_cases.ConnectError("resource_token_failed", "Meta is down")

    monkeypatch.setattr(connect_use_cases, "select_connection_resource", _upstream_down)
    failed = await clients.post("/oauth/pick", data={"t": token, "resource": "PAGE-DIRECT"})
    assert failed.status_code >= 400
    monkeypatch.setattr(connect_use_cases, "select_connection_resource", real)
    assert (await clients.post("/oauth/pick", data={"t": token, "resource": "PAGE-DIRECT"})).status_code == 200
    [secret] = await _end_user_secrets("cust_fb")
    assert secret.resource_ref == "PAGE-DIRECT"


async def test_a_google_connection_needs_no_choice(clients: AsyncClient, treg_google_app):
    state = (await _link(clients)).json()["state"]
    cb = await clients.get(f"/oauth/callback?code=AUTHCODE&state={state}")
    assert cb.status_code == 200 and "pick" not in cb.headers.get("location", "")


# ---- access tokens a platform writes into its own answers -------------------------------------
ISSUED = "EAA" + "FakeTokenForTests0" * 4


def test_every_profile_on_tregs_meta_app_declares_the_tokens_it_issues():
    from treg import oauth_providers

    profiles = [p.profile_for_authorization(m.name) for p in oauth_providers.REGISTRY.values()
                for m in p.authorization_methods] + list(oauth_providers.REGISTRY.values())
    on_meta = {p.service: bool(p.issued_token) for p in profiles if p.appsecret_proof}
    assert on_meta == {"facebook": True, "instagram": True, "meta-ads": True}


@pytest.mark.parametrize("body", [
    '{"data":[{"id":"1","access_token":"%s"}]}',
    '{"data":[{"id":"1","access_token" : "a-shape-no-one-knows"}]}',
    '{"data":[{"id":"1","note":"%s"}]}',
    '[{"code":200,"body":"{\\"access_token\\":\\"%s\\",\\"note\\":\\"%s\\"}"}]',
    '{"paging":{"next":"https:\\/\\/graph.facebook.com\\/1?access_token=%s&after=c"}}',
    '{"next":"https://example.com/?u=x%%3Faccess_token%%3D%s"}',
    '{"next":"https://example.com/?access_token\\u003d%s"}',
])
def test_an_issued_token_is_hidden_wherever_it_stands(body):
    import json

    from treg import oauth_providers
    from treg.application.call.evidence import hide_issued_tokens

    body = body.replace("%s", ISSUED).replace("%%", "%")
    hidden = hide_issued_tokens(body.encode(), oauth_providers.get("facebook").issued_token).decode()
    assert ISSUED not in hidden and "a-shape-no-one-knows" not in hidden and "***" in hidden
    json.loads(hidden)


async def _facebook_connected(clients: AsyncClient, monkeypatch) -> None:
    from test_connections import _meta_test_provider
    monkeypatch.setenv("TREG_META_CLIENT_ID", "treg-meta-cid")
    monkeypatch.setenv("TREG_META_CLIENT_SECRET", "treg-meta-csec")
    get_settings.cache_clear()
    _meta_test_provider(monkeypatch, "facebook", base_url="http://upstream/v25.0")
    state = (await _link(clients, "cust_fb", provider="facebook")).json()["state"]
    cb = await clients.get(f"/oauth/callback?code=AUTHCODE&state={state}")
    token = cb.headers["location"].split("t=", 1)[1]
    assert (await clients.post("/oauth/pick", data={"t": token, "resource": "PAGE-DIRECT"})).status_code == 200


async def _team_facebook(clients: AsyncClient) -> None:
    from test_connections import _connect_byo
    team = await _connect_byo(clients, provider="facebook", name="facebook")
    r = await clients.post(f"/connections/{team['secret_id']}/resource", json={"resource_ref": "PAGE-DIRECT"})
    assert r.status_code == 200, r.text


@pytest.mark.parametrize("status", [200, 400])
@pytest.mark.parametrize("target", [
    "facebook/PAGE-DIRECT/posts?fields=id", "facebook.facebook.page.posts?page_id=PAGE-DIRECT&fields=id"])
async def test_an_end_users_answer_carries_no_issued_token(clients: AsyncClient, monkeypatch, status, target):
    from test_marketplace_call import _fake_relay
    from treg import audit

    await _facebook_connected(clients, monkeypatch)
    answer = f'{{"data":[{{"id":"1","name":"Page","note":"{ISSUED}"}}]}}'.encode()
    monkeypatch.setattr(call_service, "relay", _fake_relay(status, answer))
    mine = await clients.get(f"/call/{target}", headers=_as("cust_fb"))
    assert mine.status_code == status, mine.text
    assert mine.json() == {"data": [{"id": "1", "name": "Page", "note": "***"}]}
    await _team_facebook(clients)
    team = await clients.get(f"/call/{target}")
    assert (team.status_code, team.content) == (status, answer)
    await audit.drain()
    async with session_maker() as db:
        [row] = (await db.execute(select(CallRecord).where(CallRecord.end_user_id.is_not(None)))).scalars()
    assert ISSUED not in row.model_dump_json()


async def test_an_end_users_answer_that_cannot_be_read_is_not_relayed(clients: AsyncClient, monkeypatch):
    from test_marketplace_call import _fake_relay

    await _facebook_connected(clients, monkeypatch)
    monkeypatch.setattr(call_service, "_ERROR_SCAN_MAX", 10)
    monkeypatch.setattr(call_service, "relay", _fake_relay(200, b'{"note":"' + ISSUED.encode() + b'"}'))
    r = await clients.get("/call/facebook/PAGE-DIRECT/posts?fields=id", headers=_as("cust_fb"))
    assert r.status_code == 502 and ISSUED not in r.text and "ask for fewer" in r.text


# ---- tasks and jobs of another end user --------------------------------------------------------
async def test_an_end_user_follows_only_their_own_task(
    clients: AsyncClient, treg_google_app, minimax_platform, monkeypatch,
):
    from test_asynctasks import _submit_minimax
    from test_marketplace_call import _fake_relay

    for eid in ("cust_a", "cust_b"):
        assert (await _link(clients, eid)).status_code == 200
    clients.headers.update(_as("cust_a"))
    call_id = await _submit_minimax(clients, monkeypatch, "task-1")
    del clients.headers["X-Treg-End-User"]
    monkeypatch.setattr(call_service, "relay", _fake_relay(
        200, b'{"task_id":"task-1","status":"Processing","base_resp":{"status_code":0}}'))
    for headers in (_as("cust_a"), {}):
        r = await clients.get(f"/tasks/{call_id}", headers=headers)
        assert r.status_code == 200 and r.json()["task_id"] == "task-1", r.text
        assert r.json()["state"] == "pending"
        assert (await clients.post(f"/tasks/{call_id}", content=b"x", headers=headers)).status_code == 409
    for eid in ("cust_b", "nobody"):
        for r in (await clients.get(f"/tasks/{call_id}", headers=_as(eid)),
                  await clients.post(f"/tasks/{call_id}", content=b"x", headers=_as(eid))):
            assert r.status_code == 404 and r.json()["detail"]["error"] == "task_not_found"
            assert "task-1" not in r.text


async def test_an_end_user_polls_only_their_own_lookup(clients: AsyncClient, treg_google_app, monkeypatch):
    from test_marketplace_call import _fake_relay

    monkeypatch.setattr(call_service, "relay", _fake_relay(200, b'{"output":{"githubAgentRunId":"run-1"}}'))
    for eid in ("cust_a", "cust_b"):
        assert (await _link(clients, eid)).status_code == 200
    assert (await clients.post("/secrets", json={
        "name": "fiber-ai", "value": "team-key", "provider": "fiber-ai"})).status_code == 200
    started = await clients.post("/call/fiber-ai.people.github.to_linkedin.trigger", headers=_as("cust_a"),
                                 json={"people": [{"githubUsername": "someone"}]})
    assert started.status_code == 200, started.text
    statuses = [(await clients.post("/call/fiber-ai.people.github.to_linkedin.poll", headers=headers,
                                    json={"githubAgentRunId": "run-1"})).status_code
                for headers in (_as("cust_a"), _as("cust_b"), {})]
    assert statuses == [200, 404, 200]


CAPTIONS = "tikhub.x.youtube-web-v2-get-video-captions"


async def _captions(clients: AsyncClient, monkeypatch, answer: bytes, **kw):
    from test_marketplace_call import _fake_relay
    monkeypatch.setattr(call_service, "relay", _fake_relay(200, answer))
    return await clients.get(f"/call/{CAPTIONS}?video_id=v1&language_code=en", **kw)


async def test_a_captions_job_is_read_by_whoever_paid_for_it(
    clients: AsyncClient, treg_google_app, platform_on, monkeypatch,
):
    from conftest import verified_signup

    for eid in ("cust_a", "cust_b"):
        assert (await _link(clients, eid)).status_code == 200
    started = await _captions(
        clients, monkeypatch, b'{"data":{"status":"processing","job_id":"job-1"}}', headers=_as("cust_a"))
    assert started.status_code == 200 and started.headers["X-Treg-Cost-Micro"] != "0", started.text

    async def _read(**kw):
        return await clients.get(f"/call/{CAPTIONS}-result?job_id=job-1", **kw)

    assert [(await _read(headers=h)).status_code for h in (_as("cust_a"), _as("cust_b"), {})] == [200, 404, 200]
    other = await verified_signup(clients, json={"email": "other-team@example.com"})
    refused = await _read(headers={"X-Treg-Token": other.json()["token"]})
    assert refused.status_code == 403 and "async_resource_not_owned" in refused.text


async def test_only_a_finished_captions_answer_is_served_again(clients: AsyncClient, platform_on, monkeypatch):
    from treg import archive

    for name, value in (("MODE", "serve"), ("SERVE_ENDPOINTS", "*"), ("SERVE_PERCENT", "100")):
        monkeypatch.setenv(f"TREG_ARCHIVE_{name}", value)
    get_settings.cache_clear()
    job, done = b'{"data":{"status":"processing","job_id":"job-1"}}', b'{"data":{"content":"words"}}'
    for answer, expected in ((job, job), (done, done), (job, done)):
        r = await _captions(clients, monkeypatch, answer)
        assert r.content == expected, r.text
        await archive.drain()


# ---- what an app sees -------------------------------------------------------------------------
async def test_a_plain_link_asks_to_read_and_the_connection_shows_what_was_granted(clients: AsyncClient, monkeypatch):
    await _facebook_connected(clients, monkeypatch)
    asked = [parse_qs(urlsplit((await _link(clients, "cust_fb", provider="facebook", **level)).json()[
        "consent_url"]).query)["scope"][0] for level in ({}, {"capability": "post"})]
    assert ["pages_manage_posts" in scopes for scopes in asked] == [False, True]
    [seen] = (await clients.get("/end-users/cust_fb")).json()["connections"]
    assert (seen["account_id"], seen["capabilities"]) == ("PAGE-DIRECT", ["read"])
    team = (await clients.post("/oauth/start", json={"provider": "facebook"})).json()
    assert "pages_manage_posts" in team["consent_url"]


@pytest.mark.parametrize("pending, asked", [("", "instagram_business_basic"), ("instagram-login", "pages_show_list")])
async def test_a_plain_instagram_link_keeps_the_sign_in_method_this_server_offers(
        clients: AsyncClient, monkeypatch, pending, asked):
    from treg.config import get_settings
    for app in ("INSTAGRAM", "META"):
        monkeypatch.setenv(f"TREG_{app}_CLIENT_ID", "app")
        monkeypatch.setenv(f"TREG_{app}_CLIENT_SECRET", "app-secret")
    monkeypatch.setenv("TREG_OAUTH_REVIEW_PENDING", pending)
    get_settings.cache_clear()
    try:
        link = (await _link(clients, "cust_ig", provider="instagram")).json()["consent_url"]
    finally:
        monkeypatch.undo()
        get_settings.cache_clear()
    assert asked in link and "instagram_business_content_publish" not in link


async def test_a_refusal_names_its_kind_in_a_header(clients: AsyncClient, treg_google_app):
    await _link(clients, "cust_a")
    for path, headers, code in (
        (f"/call/{GSC}.sites", _as("cust_a"), "end_user_not_connected"),
        ("/call/hunter.no.such.tool", {}, "target_not_found"),
        ("/end-users/nobody", {}, "unknown_end_user"),
        (f"/call/{GSC}.sites", {"X-Treg-Token": "wrong"}, "invalid_token"),
    ):
        r = await clients.get(path, headers=headers)
        assert r.status_code >= 400 and r.headers["X-Treg-Error-Code"] == code, r.text


# ---- limits and the team's own choices --------------------------------------------------------
async def _settings(clients: AsyncClient, **values) -> dict:
    r = await clients.patch(f"/orgs/{await _org_id()}/settings", json=values)
    assert r.status_code == 200, r.text
    return r.json()


async def _limit(clients: AsyncClient, eid: str, **values) -> None:
    r = await clients.put(f"/end-users/{eid}/limits", json=values)
    assert r.status_code == 200, r.text


async def test_a_daily_call_limit_counts_free_calls_on_the_end_users_own_account(
    clients: AsyncClient, treg_google_app, used,
):
    for eid in ("cust_a", "cust_b", "cust_c"):
        await _end_user_connects(clients, eid)
    await _settings(clients, end_user_calls_per_day=2)
    await _limit(clients, "cust_b", calls_per_day=-1)
    await _limit(clients, "cust_c", calls_per_day=0)
    for eid, expected in (("cust_a", [200, 200, 429]), ("cust_b", [200] * 3), ("cust_c", [429])):
        answers = [await clients.get(f"/call/{GSC}.sites", headers=_as(eid)) for _ in expected]
        assert [r.status_code for r in answers] == expected, eid
        if expected[-1] == 429:
            assert answers[-1].headers["X-Treg-Error-Code"] == "end_user_call_cap_reached"
            assert 0 < int(answers[-1].headers["Retry-After"]) <= 86400
    await _limit(clients, "cust_c", calls_per_day=None)  # back on the team's limit
    assert (await clients.get(f"/call/{GSC}.sites", headers=_as("cust_c"))).status_code == 200
    async with session_maker() as db:  # a new day starts again from zero
        await db.execute(update(EndUser).values(calls_today_day=date(2020, 1, 1)))
        await db.commit()
    assert (await clients.get(f"/call/{GSC}.sites", headers=_as("cust_a"))).status_code == 200


async def test_a_daily_spend_limit_holds_one_end_user_and_never_the_team(
    clients: AsyncClient, treg_google_app, platform_on, monkeypatch,
):
    from test_marketplace_call import EP, _fake_relay
    from treg.application.call import service as call_service

    monkeypatch.setattr(call_service, "relay", _fake_relay(200, b'{"data":{"items":[]}}'))
    for eid in ("cust_a", "cust_b"):
        assert (await _link(clients, eid)).status_code == 200
    call = f"/call/{EP}?aweme_id="
    cost = int((await clients.get(call + "1", headers=_as("cust_a"))).headers["X-Treg-Cost-Micro"])
    assert cost > 0
    await _settings(clients, end_user_daily_cap_micro=cost * 2)
    assert (await clients.get(call + "2", headers=_as("cust_a"))).status_code == 200
    refused = await clients.get(call + "3", headers=_as("cust_a"))
    assert refused.status_code == 429 and refused.json()["detail"]["error"] == "end_user_spend_cap_reached"
    assert int(refused.headers["Retry-After"]) > 0
    await _settings(clients, end_user_daily_cap_micro=1)
    tiny = (await clients.get(call + "3", headers=_as("cust_a"))).json()["detail"]["message"]
    assert tiny.startswith("this call can cost up to $") and "of $0.000001 used" in tiny
    await _settings(clients, end_user_daily_cap_micro=cost * 2)
    assert [(await clients.get(call + "4", headers=h)).status_code for h in (_as("cust_b"), {})] == [200, 200]
    await _limit(clients, "cust_a", daily_cap_micro=-1)
    assert (await clients.get(call + "5", headers=_as("cust_a"))).status_code == 200
    keys = (await clients.get(f"/orgs/{await _org_id()}/tag-keys")).json()
    assert "end-user" not in keys["seen"]


async def test_a_team_turns_off_its_own_platforms_only_from_the_ones_treg_allows(
    clients: AsyncClient, treg_google_app, used,
):
    await _end_user_connects(clients, "cust_42")
    before = await _settings(clients)
    assert before["end_user_providers"] == before["end_user_providers_allowed"] and GSC in before["end_user_providers"]
    org = await _org_id()
    assert (await clients.patch(f"/orgs/{org}/settings", json={"end_user_providers": ["tiktok"]})).status_code == 422
    for chosen, status in ((["facebook"], 403), ([GSC], 200)):
        assert (await _settings(clients, end_user_providers=chosen))["end_user_providers"] == chosen
        assert (await clients.get(f"/call/{GSC}.sites", headers=_as("cust_42"))).status_code == status
        assert (await _link(clients)).status_code == status


async def test_a_save_keeps_the_teams_choice_for_a_platform_treg_paused(clients: AsyncClient, monkeypatch):
    from treg.config import get_settings

    monkeypatch.setattr(get_settings(), "end_user_paused_providers", "x")
    saved = await _settings(clients, end_user_providers=["facebook"])
    assert saved["end_user_providers"] == ["facebook"] and "x" not in saved["end_user_providers_allowed"]
    monkeypatch.setattr(get_settings(), "end_user_paused_providers", "")
    assert (await _settings(clients))["end_user_providers"] == ["facebook", "x"]
