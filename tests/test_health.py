"""Phase B: credential health — probe each tool, refresh-test each oauth secret, alert owners.

The conftest upstream serves any path (200) and has /status/{code} via the echo catch-all only
returning 200, so we drive invalid cases through a real failure (a probe to a dead host) and
through an unrefreshable oauth secret.
"""

from __future__ import annotations

import json

from fastapi import FastAPI, Request
from httpx import ASGITransport, AsyncClient

from treg import crypto
from treg.health import _probe
from treg.models import Secret, Tool
from conftest import verified_signup


async def test_probe_marks_ok(clients: AsyncClient):
    sid = (await clients.post("/secrets", json={"name": "k", "value": "V"})).json()["id"]
    await clients.post(
        "/tools",
        json={"name": "ok-tool", "base_url": "http://upstream", "secret_id": sid, "health_check": {"path": "ping"}},
    )
    report = (await clients.post("/health/run")).json()
    assert report["checked"] == 1
    health = {h["name"]: h for h in (await clients.get("/health")).json()}
    assert health["k"]["status"] == "ok"
    assert "HTTP 200" in health["k"]["detail"]
    assert "+00:00" not in health["k"]["checked_at"]


async def test_probe_failure_marks_invalid(clients: AsyncClient):
    sid = (await clients.post("/secrets", json={"name": "bad", "value": "V"})).json()["id"]
    # Force a failing verdict via an expect_status mismatch: the echo upstream answers 200, we
    # require 503, so _probe's expect-status branch returns "invalid".
    await clients.post(
        "/tools",
        json={"name": "bad-tool", "base_url": "http://upstream", "secret_id": sid,
              "health_check": {"path": "ping", "expect_status": 503}},  # echo returns 200 != 503
    )
    await clients.post("/health/run")
    health = {h["name"]: h for h in (await clients.get("/health")).json()}
    assert health["bad"]["status"] == "invalid"  # expected 503, got 200
    # persistence: a fresh read (new request/session) still shows the stored verdict
    health2 = {h["name"]: h for h in (await clients.get("/health")).json()}
    assert health2["bad"]["status"] == "invalid"


async def test_unrefreshable_oauth_secret_flagged_invalid(clients: AsyncClient):
    # oauth blob with refresh fields but a token_uri that 404s -> refresh fails -> invalid.
    blob = json.dumps({
        "access_token": "X", "refresh_token": "RT", "client_id": "c", "client_secret": "s",
        "token_uri": "http://upstream/nonexistent-token-endpoint", "expires_at": 0,
    })
    sid = (await clients.post("/secrets", json={"name": "oa", "kind": "oauth", "value": blob})).json()["id"]
    await clients.post("/tools", json={"name": "oa-tool", "base_url": "http://upstream", "secret_id": sid, "injector": "oauth"})
    await clients.post("/health/run")
    health = {h["name"]: h for h in (await clients.get("/health")).json()}
    assert health["oa"]["status"] == "invalid"
    assert "refresh failed" in health["oa"]["detail"]


async def test_oauth_refresh_ok_marks_ok(clients: AsyncClient):
    blob = json.dumps({
        "access_token": "X", "refresh_token": "RT", "client_id": "c", "client_secret": "s",
        "token_uri": "http://upstream/token", "expires_at": 0,  # /token returns a fresh token
    })
    sid = (await clients.post("/secrets", json={"name": "oa2", "kind": "oauth", "value": blob})).json()["id"]
    await clients.post("/tools", json={"name": "oa2-tool", "base_url": "http://upstream", "secret_id": sid, "injector": "oauth"})
    await clients.post("/health/run")
    health = {h["name"]: h for h in (await clients.get("/health")).json()}
    assert health["oa2"]["status"] == "ok"


async def test_owner_webhook_alerted_on_invalid(clients: AsyncClient):
    # register a second user WITH a webhook that the upstream RECORDS; their bad cred must trigger a
    # real POST to that webhook (not merely land in the invalid list).
    from treg.api import app
    r = await _with_webhook(clients, "owner2@x.dev", "http://upstream/hook")
    tok = r.json()["token"]
    h2 = {"X-Treg-Token": tok}
    blob = json.dumps({"access_token": "X", "refresh_token": "RT", "client_id": "c", "client_secret": "s",
                       "token_uri": "http://upstream/nope", "expires_at": 0})
    sid = (await clients.post("/secrets", headers=h2, json={"name": "o2", "kind": "oauth", "value": blob})).json()["id"]
    await clients.post("/tools", headers=h2, json={"name": "o2-tool", "base_url": "http://upstream", "secret_id": sid, "injector": "oauth"})
    report = (await clients.post("/health/run", headers=h2)).json()
    assert any(i["name"] == "o2" and i["owner"] == "owner2@x.dev" for i in report["invalid"])
    # the webhook actually fired (this is what the test exists to prove)
    assert any(hit.get("owner") == "owner2@x.dev" for hit in app.state.hook_hits)


async def test_team_org_invalid_credential_still_alerts(clients: AsyncClient):
    # A team org's memberships carry no webhook_url (only the personal org gets one at registration);
    # an invalid team credential must still alert via the org owner's webhook fallback.
    from treg.api import app
    owner = await _with_webhook(clients, "team-owner@x.dev", "http://upstream/hook")
    ot = owner.json()["token"]
    team = (await clients.post("/orgs", headers={"X-Treg-Token": ot}, json={"name": "Team"})).json()
    th = {"X-Treg-Token": team["token"]}  # a team-org token — its membership has NO webhook_url
    blob = json.dumps({"access_token": "X", "refresh_token": "RT", "client_id": "c", "client_secret": "s",
                       "token_uri": "http://upstream/nope", "expires_at": 0})
    sid = (await clients.post("/secrets", headers=th, json={"name": "tc", "kind": "oauth", "value": blob})).json()["id"]
    await clients.post("/tools", headers=th, json={"name": "tc-tool", "base_url": "http://upstream", "secret_id": sid, "injector": "oauth"})
    await clients.post("/health/run", headers=th)
    assert any(hit.get("owner") == "team-owner@x.dev" for hit in app.state.hook_hits)  # fell back to the org owner


async def test_malformed_health_check_does_not_500_the_batch(clients: AsyncClient):
    """A single tool in a bad state (here: a health_check stored as a string, not a dict) must NOT
    crash the whole batch — run_all isolates each tool and marks it 'unknown'. Regression: prod
    `treg health --run` 500'd batch-wide on one weird tool."""
    from sqlmodel import update
    from treg.infra.db import session_maker
    from treg.models import Tool
    good = (await clients.post("/secrets", json={"name": "good", "value": "V"})).json()["id"]
    bad = (await clients.post("/secrets", json={"name": "weird", "value": "V"})).json()["id"]
    await clients.post("/tools", json={"name": "healthy", "base_url": "http://upstream",
                                       "secret_id": good, "health_check": {"path": "ping"}})
    await clients.post("/tools", json={"name": "broken", "base_url": "http://upstream", "secret_id": bad})
    async with session_maker() as s:  # poke a malformed (string) health_check straight into the row
        await s.execute(update(Tool).where(Tool.name == "broken").values(health_check="not-a-dict"))
        await s.commit()
    r = await clients.post("/health/run")
    assert r.status_code == 200  # was 500 — the batch now survives the bad tool
    health = {h["name"]: h for h in (await clients.get("/health")).json()}
    assert health["good"]["status"] == "ok"       # the healthy tool still validated in the same run
    assert health["weird"]["status"] == "unknown"  # the bad tool contained, not crashed


# Module scope on purpose: this file uses `from __future__ import annotations`, so FastAPI resolves
# a route's `Request` annotation out of module globals. Declared inside the test, it 422s instead.
_seen: list[dict] = []
_up = FastAPI()


@_up.get("/v3/channels")
async def _channels(request: Request) -> dict:
    _seen.append(dict(request.query_params))
    return {"items": []}


async def test_probe_preserves_a_query_string_in_the_probe_path():
    """httpx REPLACES a URL's query when `params` is passed — even an empty list. A probe path that
    carries its own query (YouTube's ?part=id&mine=true) must survive that, or a healthy credential
    gets probed at a bare path, 400s, and is reported invalid."""
    tool = Tool(
        name="youtube", base_url="http://up", host="up",
        health_check={"method": "GET", "path": "/v3/channels?part=id&mine=true"},
        bindings=[{"secret_id": 1, "injector": "env", "location": "header",
                   "name": "Authorization", "format": "Bearer {secret}"}],
    )
    smap = {1: Secret(id=1, name="yt", value=crypto.encrypt("TOKEN"))}
    _seen.clear()
    async with AsyncClient(transport=ASGITransport(app=_up), base_url="http://up") as c:
        status, detail = await _probe(tool, smap, c)
    assert status == "ok", detail
    assert _seen == [{"part": "id", "mine": "true"}]

    # …and an injected query credential must be ADDED to that query, not replace it.
    tool.bindings = [{"secret_id": 1, "injector": "env", "location": "query", "name": "key"}]
    _seen.clear()
    async with AsyncClient(transport=ASGITransport(app=_up), base_url="http://up") as c:
        status, detail = await _probe(tool, smap, c)
    assert status == "ok", detail
    assert _seen == [{"part": "id", "mine": "true", "key": "TOKEN"}]


async def _with_webhook(client, email, url):
    """A verified owner whose membership carries an alert webhook (existing rows may hold one)."""
    from sqlmodel import select
    from treg.infra.db import session_maker
    from treg.models import Membership
    r = await verified_signup(client, json={"email": email})
    async with session_maker() as db:
        m = (await db.execute(select(Membership).where(Membership.org_id == r.json()["org_id"]))).scalar_one()
        m.webhook_url = url
        await db.commit()
    return r


_ads_seen: list[dict] = []
_ads = FastAPI()


@_ads.get("/v25/customers:listAccessibleCustomers")
async def _ads_probe(request: Request) -> dict:
    _ads_seen.append({
        "authorization": request.headers.get("authorization"),
        "developer_token": request.headers.get("developer-token"),
    })
    if request.headers.get("developer-token") != "dev-token-test":
        from fastapi.responses import JSONResponse
        return JSONResponse({"error": "missing developer token"}, status_code=401)
    if request.headers.get("authorization") != "Bearer oauth-token":
        from fastapi.responses import JSONResponse
        return JSONResponse({"error": "missing bearer"}, status_code=401)
    return {"resourceNames": []}


@_ads.get("/denied")
async def _ads_denied(request: Request) -> dict:
    from fastapi.responses import JSONResponse
    return JSONResponse({"error": "denied"}, status_code=401)


async def test_probe_injects_a_platform_setting_binding(monkeypatch):
    """A google-ads tool binds the user's OAuth secret and a platform developer-token that has no
    secret_id. The health probe must inject that platform value the way a real call does, instead
    of raising KeyError 'secret_id' and reporting the working connection invalid."""
    from treg.config import get_settings

    settings = get_settings()
    monkeypatch.setattr(settings, "proxy_ssrf_check", False)
    monkeypatch.setattr(settings, "google_ads_developer_token", "dev-token-test")

    oauth = {"secret_id": 1, "injector": "oauth", "location": "header",
             "name": "Authorization", "format": "Bearer {secret}", "secret_field": "access_token"}
    platform = {"platform_setting": "google_ads_developer_token", "injector": "env",
                "location": "header", "name": "developer-token", "format": "{secret}"}
    dangling = {"secret_id": 99, "injector": "env", "location": "header",
                "name": "X-Other", "format": "{secret}"}
    tool = Tool(
        name="google-ads", base_url="http://up", host="up",
        health_check={"method": "GET", "path": "/v25/customers:listAccessibleCustomers"},
        bindings=[oauth, platform],
    )
    smap = {1: Secret(id=1, name="google-ads", kind="oauth",
                      value=crypto.encrypt('{"access_token":"oauth-token"}'))}

    _ads_seen.clear()
    async with AsyncClient(transport=ASGITransport(app=_ads), base_url="http://up") as c:
        status, detail = await _probe(tool, smap, c)
    assert status == "ok", detail
    assert _ads_seen == [{"authorization": "Bearer oauth-token", "developer_token": "dev-token-test"}]

    # Binding order does not matter, and a dangling secret binding is still skipped.
    tool.bindings = [platform, dangling, oauth]
    _ads_seen.clear()
    async with AsyncClient(transport=ASGITransport(app=_ads), base_url="http://up") as c:
        status, detail = await _probe(tool, smap, c)
    assert status == "ok", detail
    assert _ads_seen == [{"authorization": "Bearer oauth-token", "developer_token": "dev-token-test"}]

    # A platform credential this server does not have is a config failure, and the detail names
    # the setting rather than any credential value.
    monkeypatch.setattr(settings, "google_ads_developer_token", "")
    tool.bindings = [oauth, platform]
    _ads_seen.clear()
    async with AsyncClient(transport=ASGITransport(app=_ads), base_url="http://up") as c:
        status, detail = await _probe(tool, smap, c)
    assert status == "invalid"
    assert detail == "injection failed: this server has no google_ads_developer_token configured"
    assert _ads_seen == []
    assert "dev-token-test" not in detail

    # An upstream 401 is still invalid once both credentials were injected.
    monkeypatch.setattr(settings, "google_ads_developer_token", "dev-token-test")
    tool.health_check = {"method": "GET", "path": "/denied"}
    async with AsyncClient(transport=ASGITransport(app=_ads), base_url="http://up") as c:
        status, detail = await _probe(tool, smap, c)
    assert status == "invalid"
    assert detail == "probe HTTP 401"
