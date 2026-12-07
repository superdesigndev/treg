"""A connect started on a configured host alias uses that host's registered OAuth app."""

from __future__ import annotations

import hashlib
import hmac
import json
from urllib.parse import parse_qs, urlsplit

import pytest
from httpx import AsyncClient
from pydantic import ValidationError

from treg import crypto, oauth_providers
from treg.api import app
from treg.config import Settings, get_settings
from treg.infra.db import session_maker
from treg.models import Secret

REVIEW = {"client_id": "review-cid", "client_secret": "review-csec"}


@pytest.fixture
def host_apps(monkeypatch):
    monkeypatch.setenv("TREG_INSTAGRAM_CLIENT_ID", "instagram-cid")
    monkeypatch.setenv("TREG_INSTAGRAM_CLIENT_SECRET", "instagram-csec")
    monkeypatch.setenv("TREG_META_CLIENT_ID", "meta-cid")
    monkeypatch.setenv("TREG_META_CLIENT_SECRET", "meta-csec")
    monkeypatch.setenv("TREG_PUBLIC_HOST_ALIASES", '["review.example"]')
    monkeypatch.setenv("TREG_OAUTH_HOST_APPS", json.dumps(
        {"review.example": {"instagram": REVIEW, "meta": {"client_id": "meta-review", "client_secret": "meta-review-csec"}}}))
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


async def _connect(clients: AsyncClient, host: str | None) -> tuple[str, dict, dict]:
    headers = {"host": host} if host else {}
    started = await clients.post("/oauth/start", json={"provider": "instagram", "capability": "manage"},
                                 headers=headers)
    assert started.status_code == 200, started.text
    consent_client = parse_qs(urlsplit(started.json()["consent_url"]).query)["client_id"][0]
    state = started.json()["state"]
    assert (await clients.get(f"/oauth/callback?code=AUTHCODE&state={state}")).status_code == 200
    status = (await clients.get(f"/oauth/status/{state}")).json()
    assert status["status"] == "done", status
    exchange = next(hit["instagram_code_exchange"] for hit in reversed(app.state.hook_hits)
                    if "instagram_code_exchange" in hit)
    async with session_maker() as db:
        blob = json.loads(crypto.decrypt((await db.get(Secret, status["secret_id"])).value))
    return consent_client, exchange, blob


async def test_connect_on_an_alias_host_uses_that_hosts_app(clients: AsyncClient, host_apps):
    consent_client, exchange, blob = await _connect(clients, "review.example")
    assert consent_client == "review-cid"
    assert exchange == REVIEW
    assert blob["client_id"] == "review-cid"


async def test_connect_on_the_main_host_or_an_unknown_host_keeps_the_configured_app(
    clients: AsyncClient, host_apps,
):
    for host in (None, "attacker.example"):
        consent_client, exchange, blob = await _connect(clients, host)
        assert consent_client == "instagram-cid"
        assert exchange == {"client_id": "instagram-cid", "client_secret": "instagram-csec"}
        assert blob["client_id"] == "instagram-cid"


def test_tokens_from_an_override_app_get_that_apps_secret(host_apps):
    page = oauth_providers.INSTAGRAM.profile_for_authorization("facebook-page")
    url = f"{page.base_url}/me/accounts"
    proof = oauth_providers.appsecret_proof(page, "meta-review", "PAGE-TOKEN", url)
    assert proof == hmac.new(b"meta-review-csec", b"PAGE-TOKEN", hashlib.sha256).hexdigest()
    assert oauth_providers.appsecret_proof(page, "someone-elses-app", "PAGE-TOKEN", url) is None
    refresh = oauth_providers.platform_refresh_blob(
        "instagram", "facebook-page", {"client_id": "meta-review", "refresh_token": "r"})
    assert refresh and refresh["client_secret"] == "meta-review-csec"


@pytest.mark.parametrize("apps", [
    {"not-an-alias.example": {"instagram": REVIEW}},
    {"review.example": {"no-such-app": REVIEW}},
    {"review.example": {"instagram": {"client_id": "review-cid"}}},
])
def test_host_apps_must_name_an_alias_a_known_app_and_both_credentials(apps):
    with pytest.raises(ValidationError):
        Settings(public_host_aliases=("review.example",), oauth_host_apps=apps)
