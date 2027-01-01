"""Shared test fixtures.

The "upstream" is a tiny in-process ASGI echo app. The registry's shared httpx client is
pointed at it via ASGITransport, so the relay path runs for real, just without a socket.
The `clients` fixture also registers a user and authes the client by default.
"""

from __future__ import annotations

import asyncio
import atexit
import contextlib
import glob
import hashlib
import hmac
import json
import logging
import os
import socket
import tempfile
import time
from pathlib import Path

# Tests and their CLI subprocesses must never emit production analytics.
os.environ["TREG_TELEMETRY"] = "0"

# A deployment's Secrets Manager source outranks the environment, so a shell that names one would
# hand the suite production credentials and its database URL. Tests that need it set it themselves.
os.environ.pop("TREG_AWS_SECRET_ID", None)

# Isolate the test DB from any .env / running dev server BEFORE importing treg (the engine is
# built at import time). A real env var overrides the .env file in pydantic-settings.
# TREG_TEST_DB_URL (not TREG_DATABASE_URL - a stray production URL in a shell must never become the
# test target) points the suite at a specific database, e.g. the Postgres CI job.
# Otherwise every test process gets its OWN sqlite file, named by pid: processes sharing one file
# wipe each other's rows mid-test, whether they are xdist workers of one run (1,022 errors on the
# first parallel run) or two runs started side by side in one checkout.
_worker = os.environ.get("PYTEST_XDIST_WORKER", "")
# The files live under the system temp dir, NOT the repo root: sixteen 600 KB databases rewritten
# on every run kept editors' file watchers busy re-indexing the working tree.
_db_dir = os.path.join(tempfile.gettempdir(), "treg-tests")
os.makedirs(_db_dir, exist_ok=True)
_db_file = os.path.join(_db_dir, f"treg-test-{os.getpid()}.db")
atexit.register(lambda: [os.remove(p) for p in glob.glob(_db_file + "*")])
_default = f"sqlite+aiosqlite:///{_db_file}"


async def ensure_postgres_database(url: str, name: str) -> str:
    """Create database `name` on `url`'s server unless it exists -> its URL."""
    import asyncpg
    from sqlalchemy.engine import make_url

    base = make_url(url)
    conn = await asyncpg.connect(base.set(drivername="postgresql").render_as_string(hide_password=False))
    try:
        if not await conn.fetchval("SELECT 1 FROM pg_database WHERE datname = $1", name):
            await conn.execute(f'CREATE DATABASE "{name}"')
    finally:
        await conn.close()
    return base.set(database=name).render_as_string(hide_password=False)


def _per_worker_postgres(url: str) -> str:
    """An xdist worker against Postgres gets its own database (treg_test_gw0, ...), created on first
    use: `reset_db()` empties every table, so workers sharing one database wipe each other's rows."""
    import asyncio
    from sqlalchemy.engine import make_url

    return asyncio.run(ensure_postgres_database(url, f"{make_url(url).database}_{_worker}"))


_test_db_url = os.environ.get("TREG_TEST_DB_URL")
if _test_db_url and _worker and _test_db_url.startswith("postgresql"):
    # Resolved once per process: tests that import `tests.conftest` load this module a second time.
    _test_db_url = os.environ.get("TREG_TEST_DB_URL_WORKER") or _per_worker_postgres(_test_db_url)
    os.environ["TREG_TEST_DB_URL_WORKER"] = _test_db_url
os.environ["TREG_DATABASE_URL"] = _test_db_url or _default
# A server on Postgres refuses to start without a Fernet key (`verify_db`), as production always has
# one; only a local SQLite server may fall back to an ephemeral key.
if (_test_db_url or "").startswith("postgresql"):
    os.environ.setdefault("TREG_SECRET_KEY", "dHJlZy10ZXN0LWtleS1mb3ItcG9zdGdyZXMtcnVucyE=")
# Replica tests opt in explicitly; never inherit a real replica from the shell or .env.
os.environ["TREG_READ_DATABASE_URL"] = ""
# The background pool goes through a pooler only when TREG_TEST_POOLER_URL names one (CONTRIBUTING.md).
# The API pool stays direct: tests that stage lock waits read real backend pids through it.
_test_pooler_url = (os.environ.get("TREG_TEST_POOLER_URL", "")
                    if (_test_db_url or "").startswith("postgresql") else "")
if _test_pooler_url:
    from sqlalchemy.engine import make_url

    _test_pooler_url = make_url(_test_pooler_url).set(
        database=make_url(_test_db_url).database).render_as_string(hide_password=False)
os.environ["TREG_API_DATABASE_URL"] = ""
os.environ["TREG_BACKGROUND_DATABASE_URL"] = _test_pooler_url
os.environ["TREG_WORKOS_API_KEY"] = ""
os.environ["TREG_WORKOS_CLIENT_ID"] = ""
os.environ["TREG_WORKOS_WEBHOOK_SECRET"] = ""
os.environ["TREG_PUBLIC_URL"] = "https://treg.to"
os.environ["TREG_OVERFLOW_MODE"] = "off"
os.environ["TREG_PROVIDER_RATE_MODE"] = "off"
os.environ["TREG_PROVIDER_RATE_ENFORCE"] = ""
os.environ["TREG_OVERFLOW_KEY_ORTHOGONAL"] = ""
os.environ["TREG_OVERFLOW_KEY_MONID"] = ""
# A merged local .env can carry newly added funded platform keys that the fixed list below has not
# learned yet. Blank their names without reading values into logs or exposing them to tests.
_local_env = Path(__file__).resolve().parents[1] / ".env"
_platform_names = {name for name in os.environ if name.startswith("TREG_PLATFORM_KEY_")}
if _local_env.exists():
    _platform_names.update(line.split("=", 1)[0].strip() for line in _local_env.read_text().splitlines()
                           if line.startswith("TREG_PLATFORM_KEY_") and "=" in line)
for _platform_name in _platform_names:
    os.environ[_platform_name] = ""
# Never let a developer's Redis URL or rollout settings turn tests into shared-store traffic.
os.environ["TREG_KV_URL"] = ""
os.environ["TREG_ORG_ENDPOINT_QUOTA_ENABLED"] = "false"
os.environ["TREG_ORG_ENDPOINT_QUOTA_REDIS_URL"] = ""
os.environ["TREG_MONEY_ADMISSION_ENABLED"] = "false"
os.environ["TREG_MONEY_ADMISSION_ORG_IDS"] = "[]"
os.environ["TREG_HOLDLESS_FREE_ORG_IDS"] = "[]"
os.environ["TREG_HOLDLESS_FREE_ALL_ORGS"] = "false"
os.environ["TREG_HOLDLESS_FREE_EXCLUDED_ORG_IDS"] = "[]"
os.environ["TREG_ORG_FLOW_CONTROL_ENABLED"] = "false"
os.environ["TREG_EMAIL_DEV_MODE"] = "true"  # tests need the returned OTP code (prod default is now False)
os.environ["TREG_RESEND_API_KEY"] = ""  # never fire a real Resend send from the test suite (send_otp/send_invite skip when empty)
os.environ["TREG_PROXY_SSRF_CHECK"] = "false"
for _k in ("ARCHIVE_BODY_EVENT_SAMPLE_PERCENT", "ARCHIVE_CHANGE_OBSERVATION_PERCENT", "CLI_CALL_EVENT_SAMPLE_PERCENT",
           "TOOL_CALLED_SAMPLE_PERCENT", "HINT_EVENT_SAMPLE_PERCENT", "MCP_BALANCE_EVENT_SAMPLE_PERCENT"):
    os.environ[f"TREG_{_k}"] = "100"
# Blank every registry credential so the suite NEVER inherits a developer's real .env. Settings
# reads .env, and a real env var beats it — so without this, a machine with Google/X/LinkedIn
# credentials configured runs a different suite than CI, and provider tests pass or fail depending
# on whose laptop they're on (google-ads autoprovisions only when a developer token is present).
# Tests that need a credential set it explicitly via monkeypatch.
for _k in (
    "GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET", "GOOGLE_ADS_DEVELOPER_TOKEN",
    "LINKEDIN_CLIENT_ID", "LINKEDIN_CLIENT_SECRET",
    "X_CLIENT_ID", "X_CLIENT_SECRET",
    "TIKTOK_CLIENT_KEY", "TIKTOK_CLIENT_SECRET",
    "META_CLIENT_ID", "META_CLIENT_SECRET",
    "POSTHOG_KEY", "ADS_CONV_REFRESH_TOKEN",
    "INSTAGRAM_CLIENT_ID", "INSTAGRAM_CLIENT_SECRET",
    "POSTIZ_CLIENT_ID", "POSTIZ_CLIENT_SECRET",
    # …and the tier-4 platform keys + their allow-list. A developer's .env carries real, FUNDED keys:
    # without this a suite run on their laptop could resolve tier 4 and spend actual money on the
    # in-process upstream's echo. Tests that exercise tier 4 set both halves via monkeypatch.
    "PLATFORM_KEY_TRYKITT", "PLATFORM_PROVIDERS", "PLATFORM_KEY_TIKHUB", "PLATFORM_KEY_DATAFORSEO", "PLATFORM_KEY_SCRAPECREATORS",
    "PLATFORM_KEY_QUICKENRICH", "PLATFORM_KEY_PROSPEO", "PLATFORM_KEY_AIARK", "PLATFORM_KEY_WIZA",
    "PLATFORM_KEY_SCRUBBY", "PLATFORM_KEY_ZEROBOUNCE", "PLATFORM_KEY_SUMBLE", "PLATFORM_KEY_MOLTSETS",
    "PLATFORM_KEY_OPENMART", "PLATFORM_KEY_LIMADATA", "PLATFORM_KEY_HARVESTAPI", "PLATFORM_KEY_FETCHINIO",
    "PLATFORM_KEY_DROPLEADS", "PLATFORM_KEY_BLITZAPI", "PLATFORM_KEY_ANYMAILFINDER",
    "PLATFORM_KEY_FINANCIALDATASETS",
    "PLATFORM_KEY_ADYNTEL", "PLATFORM_EMAIL_ADYNTEL",
    "PLATFORM_KEY_KEENABLE", "PLATFORM_KEY_OLOSTEP",
    "PLATFORM_KEY_SEARCH1API", "PLATFORM_KEY_BRAVESEARCH", "PLATFORM_KEY_UPSPRING", "PLATFORM_KEY_THESWARM",
):
    os.environ[f"TREG_{_k}"] = ""  # the test upstream is an in-process ASGI transport, not real DNS

import pytest  # noqa: E402
from fastapi import FastAPI, Request  # noqa: E402
from fastapi.responses import JSONResponse  # noqa: E402
from httpx import ASGITransport, AsyncClient  # noqa: E402

from treg.config import Settings, get_settings  # noqa: E402

Settings.model_config["env_file"] = None

from treg import audit  # noqa: E402
from treg.api import app  # noqa: E402
from treg import archive  # noqa: E402
from treg.infra.db import reset_db  # noqa: E402
from treg.domain.identity import api_keys as managed_keys  # noqa: E402
from treg.application import callers, media as media_app  # noqa: E402


# The OTP-start and other throttles (and the OTP codes) now live in the DB's `ephemeral` table, not in
# process-global dicts — so `reset_db()` (called by every client fixture) already clears them between
# tests. No separate rate-limit reset fixture is needed.


@pytest.fixture(autouse=True)
def every_setup_write_moves_the_version():
    """No code may commit a change to a team's tools, credentials, pins or deny rules without moving
    the version other processes compare (tests/team_config_guard.py)."""
    import team_config_guard as guard

    guard.install()
    guard.unmoved.clear()
    yield
    assert not guard.unmoved, (
        "a team's setup was changed without moving its version: write through a Session, or run "
        "`team_config_version.MOVE_EVERY_TEAM` in the same transaction\n" + "\n".join(guard.unmoved))


@pytest.fixture
def no_own_key_fallback(monkeypatch):
    """A test of what the team's own key alone answers: no fallback child on treg's key."""
    monkeypatch.setenv("TREG_OWN_KEY_FALLBACK", "false")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.fixture
def close_by_statements(monkeypatch):
    """A test of the close that stages its writes in a transaction, the form SQLite, a batch and a
    `purchased_only` hold always take (`money_one_statement`)."""
    from treg.application.call import settle

    monkeypatch.setattr(settle, "_closes_alone", lambda: False)


@pytest.fixture
async def load_db_module(monkeypatch):
    """`load(**settings)` imports a fresh `treg.infra.db` built from those settings, without
    replacing the application's imported engines and makers; each one is disposed afterwards."""
    import importlib.util

    from treg import config
    from treg.infra import db as infra_db

    modules = []

    def load(**settings):
        values = config.Settings(_env_file=None, **settings)
        spec = importlib.util.spec_from_file_location("treg.infra._loaded_for_test", infra_db.__file__)
        module = importlib.util.module_from_spec(spec)
        with monkeypatch.context() as patch:
            patch.setattr(config, "get_settings", lambda: values)
            spec.loader.exec_module(module)
        modules.append(module)
        return module

    yield load
    for module in modules:
        await module.dispose_engine()


@pytest.fixture
def fake_getaddrinfo(monkeypatch):
    """Override named hosts only, leaving DB and other infrastructure DNS untouched.

    An empty address list models an unresolvable host without querying external DNS.
    """
    original = socket.getaddrinfo

    def install(addresses: dict[str, list[str]]) -> None:
        def resolve(host, port, *args, **kwargs):
            if host not in addresses:
                return original(host, port, *args, **kwargs)
            if not addresses[host]:
                raise socket.gaierror(socket.EAI_NONAME, "unresolvable")
            return [
                (socket.AF_INET6 if ":" in address else socket.AF_INET,
                 socket.SOCK_STREAM, 0, "",
                 (address, port or 0, 0, 0) if ":" in address else (address, port or 0))
                for address in addresses[host]
            ]
        monkeypatch.setattr(socket, "getaddrinfo", resolve)

    return install


STALL_PROOF_TIMEOUT_S = 30.0


def pause_loop_once_in_flight(stores, calls: int, seconds: float) -> None:
    """Block the event loop, as a GC pause does, once every Redis call is in flight."""
    entered = 0
    for store in stores:
        evaluate = store._client.eval

        async def paused(*args, evaluate=evaluate):
            nonlocal entered
            entered += 1
            if entered == calls:
                asyncio.get_running_loop().call_soon(time.sleep, seconds)
            return await evaluate(*args)

        store._client.eval = paused


@pytest.fixture
def redis_stall_proof(monkeypatch):
    """For a test about what Redis answers, not about its timeouts: a paused event loop must not
    turn an answer into "unavailable"."""
    from treg.infra import kv

    monkeypatch.setattr(kv, "_TIMEOUT_S", STALL_PROOF_TIMEOUT_S)
    monkeypatch.setattr(kv, "_OPTIONAL_TIMEOUT_S", STALL_PROOF_TIMEOUT_S)


def auth_digest(value: str) -> str:
    """The echo upstream's `auth_sha256` for an `Authorization` value: which credential it got."""
    return hashlib.sha256(value.encode()).hexdigest()


def make_upstream(hook_hits: list | None = None) -> FastAPI:
    up = FastAPI()

    @up.post("/token")
    async def token() -> dict:
        # stand-in OAuth token endpoint: serves both refresh + authorization_code exchanges.
        return {"access_token": "REFRESHED", "refresh_token": "NEW-RT", "expires_in": 3600}

    @up.get("/webmasters/v3/sites")
    async def sites() -> dict:
        # stand-in for a provider's resource-listing endpoint (GSC's shape), so connection
        # discovery can be exercised without reaching Google.
        return {
            "siteEntry": [
                {"siteUrl": "sc-domain:example.com", "displayName": "Example (production)"},
                {"siteUrl": "https://staging.example/", "displayName": "Example (staging)"},
            ]
        }

    @up.post("/v25.0/oauth/access_token")
    @up.get("/v25.0/oauth/access_token")
    async def meta_token() -> dict:
        # Meta's token endpoint, serving both the code exchange (POST) and the long-lived
        # fb_exchange_token swap (GET). The ASGI transport routes every host here, so the real
        # graph.facebook.com path must exist for a registry-mode Meta connect to complete.
        return {"access_token": "META-TOKEN", "token_type": "bearer", "expires_in": 5183944}

    @up.post("/oauth/access_token")
    async def instagram_short_token(request: Request) -> dict:
        if hook_hits is not None:
            form = await request.form()
            hook_hits.append({"instagram_code_exchange": {k: form.get(k) for k in ("client_id", "client_secret")}})
        return {"access_token": "IG-SHORT-TOKEN", "user_id": 17841400000000000}

    @up.get("/access_token")
    async def instagram_long_token() -> dict:
        return {"access_token": "IG-LONG-TOKEN", "token_type": "bearer", "expires_in": 5184000}

    @up.get("/v25.0/me")
    async def instagram_identity(request: Request):
        if request.headers.get("authorization") != "Bearer IG-LONG-TOKEN":
            return JSONResponse({"error": {"message": "invalid token"}}, status_code=401)
        return {"user_id": "17841400000000000", "username": "direct_ig"}

    def _meta_proof_missing(request: Request) -> JSONResponse | None:
        # treg's Meta app requires App Secret Proof: a token it issued (META-TOKEN, PAGE-TOKEN-*) is
        # refused unless paired with HMAC-SHA256(app secret, token), as Graph does in production.
        token = request.headers.get("authorization", "").removeprefix("Bearer ")
        if token != "META-TOKEN" and not token.startswith("PAGE-TOKEN"):
            return None
        app_secret = os.environ.get("TREG_META_CLIENT_SECRET", "").encode()
        want = hmac.new(app_secret, token.encode(), hashlib.sha256).hexdigest()
        if request.query_params.get("appsecret_proof") == want:
            return None
        return JSONResponse({"error": {
            "message": "API calls from the server require an appsecret_proof argument",
            "type": "GraphMethodException", "code": 100}}, status_code=400)

    @up.get("/me/accounts")
    @up.get("/v25.0/me/accounts")
    async def meta_pages(request: Request):
        if refused := _meta_proof_missing(request):
            return refused
        # Meta's primary Page listing: what the user manages through a PERSONAL Page role. One row
        # carries both the facebook shape (id/name) and the instagram shape (nested professional
        # account), so both Meta providers can discover against the same stand-in.
        page = {
            "id": "PAGE-DIRECT", "name": "Directly Managed Page",
            "instagram_business_account": {"id": "IG-DIRECT", "username": "direct_ig"},
        }
        if "access_token" in request.query_params.get("fields", ""):
            page["access_token"] = "PAGE-TOKEN-DIRECT"
        return {"data": [page]}

    @up.get("/me/businesses")
    @up.get("/v25.0/me/businesses")
    async def meta_businesses(request: Request):
        if refused := _meta_proof_missing(request):
            return refused
        # Meta's Business walk (needs business_management): each business row nests owned_pages /
        # client_pages whose entries are shaped like /me/accounts rows. PAGE-DIRECT reappears here
        # (a personal-role Page is usually also Business-owned) to exercise dedup, and the
        # agency-owned Page without a linked Instagram account must drop out of the IG picker.
        # A token containing "noscope" emulates a connection that consented before
        # business_management was in our scopes.
        if "noscope" in request.headers.get("authorization", ""):
            return JSONResponse(
                {"error": {"message": "(#100) Missing Permission", "code": 100}}, status_code=400)
        direct = {
            "id": "PAGE-DIRECT", "name": "Directly Managed Page",
            "instagram_business_account": {"id": "IG-DIRECT", "username": "direct_ig"},
        }
        client = {
            "id": "PAGE-CLIENT", "name": "Agency Client Page",
            "instagram_business_account": {"id": "IG-CLIENT", "username": "client_ig"},
        }
        if "access_token" in request.query_params.get("fields", ""):
            direct["access_token"] = "PAGE-TOKEN-DIRECT"
            client["access_token"] = "PAGE-TOKEN-CLIENT"
        return {
            "data": [
                {"id": "BIZ-1", "owned_pages": {"data": [
                    direct,
                    {"id": "PAGE-NO-IG", "name": "Business Page Without Instagram"},
                ]}},
                {"id": "BIZ-2", "client_pages": {"data": [
                    client,
                ]}},
            ]
        }

    @up.get("/v25.0/{page_id}/conversations")
    async def instagram_conversations(page_id: str, request: Request):
        if refused := _meta_proof_missing(request):
            return refused
        if request.headers.get("authorization") == "Bearer IG-LONG-TOKEN":
            return {
                "auth": request.headers["authorization"],
                "auth_sha256": auth_digest(request.headers["authorization"]),
                "raw_path": request.scope.get("raw_path", b"").decode(),
                "data": [{"id": "IG-DIRECT-CONVERSATION-1", "ig_user_id": page_id}],
            }
        # Messaging is the regression this Meta token split fixes: the user token is valid OAuth,
        # but this edge accepts only the token of the Page linked to the selected Instagram account.
        if request.headers.get("authorization") != "Bearer PAGE-TOKEN-DIRECT":
            return JSONResponse(
                {"error": {"message": "must be called with a Page access token", "code": 190}},
                status_code=403,
            )
        if request.query_params.get("platform") != "instagram":
            return {"data": []}
        return {"data": [{"id": "IG-CONVERSATION-1", "page_id": page_id}]}

    @up.post("/v25.0/{ig_user_id}/media")
    async def instagram_media_container(ig_user_id: str, request: Request):
        # Graph's answer while the app lacks Advanced Access for publishing: the token holds the
        # scope, the app does not.
        return JSONResponse({"error": {
            "message": "Application does not have permission for this action",
            "type": "IGApiException", "code": 10, "fbtrace_id": "TRACE",
        }}, status_code=403)

    @up.get("/v25.0/{page_id}/posts")
    async def facebook_page_posts(page_id: str, request: Request):
        if refused := _meta_proof_missing(request):
            return refused
        # Meta's new Pages experience answers a user token on a Page edge with code 190 /
        # subcode 2069032. Only the token of the Page in the path is accepted.
        expected_token = {
            "PAGE-DIRECT": "PAGE-TOKEN-DIRECT",
            "PAGE-CLIENT": "PAGE-TOKEN-CLIENT",
        }.get(page_id)
        if request.headers.get("authorization") != f"Bearer {expected_token}":
            return JSONResponse(
                {"error": {"message": "A Page access token is required for this call",
                           "code": 190, "error_subcode": 2069032}},
                status_code=400,
            )
        return {"data": [{"id": f"{page_id}_POST-1", "message": "hello"}]}

    @up.post("/v25.0/{page_id}/subscribed_apps")
    async def instagram_subscribe(page_id: str, request: Request):
        if refused := _meta_proof_missing(request):
            return refused
        expected_token = {
            "PAGE-DIRECT": "PAGE-TOKEN-DIRECT",
            "PAGE-CLIENT": "PAGE-TOKEN-CLIENT",
        }.get(page_id)
        if request.headers.get("authorization") != f"Bearer {expected_token}":
            return JSONResponse(
                {"error": {"message": "must be called with a Page access token", "code": 190}},
                status_code=403,
            )
        subscribed_fields = request.query_params.get("subscribed_fields", "")
        if subscribed_fields != "messages,messaging_postbacks":
            return JSONResponse(
                {"error": {"message": "invalid subscribed_fields", "code": 100}}, status_code=400,
            )
        if hook_hits is not None:
            hook_hits.append({
                "meta_page_subscription": page_id,
                "subscribed_fields": subscribed_fields,
            })
        return {"success": True}

    @up.get("/auth.test")
    async def slack_auth_test(request: Request):
        # Faithful Slack stand-in: it answers HTTP 200 even for a DEAD token and signals failure
        # only via {"ok": false}. Checking the status alone would happily accept a bad token.
        # It also reports the token's scopes in a response HEADER, not the body.
        if "good" in request.headers.get("authorization", ""):
            return JSONResponse(
                {"ok": True, "team": "Acme Workspace", "team_id": "T0ACME", "user": "treg"},
                headers={"x-oauth-scopes": "chat:write,channels:read,users:read"},
            )
        return JSONResponse({"ok": False, "error": "invalid_auth"})

    @up.post("/hook")
    async def hook(request: Request) -> dict:
        # records health webhook POSTs so alerting tests can assert the webhook actually fired.
        if hook_hits is not None:
            hook_hits.append(await request.json())
        return {"ok": True}

    @up.get("/units")
    async def semrush_units():
        # Semrush's free unit-balance check answers HTTP 200 with a PLAIN-TEXT body, not JSON — the
        # key-connect probe must not try to JSON-parse it, or a valid key reads as "unreachable".
        from fastapi.responses import PlainTextResponse
        return PlainTextResponse("API units balance: 1200")

    @up.get("/units-bad")
    async def semrush_units_bad():
        # Semrush signals a bad key with HTTP 200 and a text body like "ERROR 120 :: ...", so the
        # probe must read the body, not the status, to reject it.
        from fastapi.responses import PlainTextResponse
        return PlainTextResponse("ERROR 120 :: wrong key")

    @up.get("/verify-field")
    async def verify_field(request: Request):
        # Emulates Apollo: HTTP 200 even for a BAD key, validity signalled only by a body field
        # (is_logged_in). A key containing "good" is valid. The probe must read the field, not status.
        ok = "good" in request.headers.get("x-api-key", "")
        return {"healthy": True, "is_logged_in": ok}

    @up.get("/credit-json-as-text")
    async def credit_json_as_text(request: Request):
        # Emulates ScrapeCreators: a real JSON body served with a text/plain content-type. The probe
        # must parse it anyway to read token_verify_field, not gate on the mislabelled header.
        from fastapi.responses import PlainTextResponse
        return PlainTextResponse('{"success":true,"creditCount":17220}')

    @up.get("/needs-query")
    async def needs_query(request: Request):
        # Emulates PDL/Akta/JustOneAPI/SpyFu: a probe_path with a required ?query. httpx drops a URL's
        # own query when params= is passed, so a valid key 400'd until the query was merged into params.
        if not request.query_params.get("field"):
            from fastapi.responses import JSONResponse
            return JSONResponse({"message": "field is required"}, status_code=400)
        return {"ok": True}

    @up.get("/requires-version")
    async def requires_version(request: Request):
        # Crustdata requires this protocol header on every route, including its free credential
        # probe. The provisioner must stamp it without asking each caller to remember it.
        if request.headers.get("x-api-version") != "2025-11-01":
            from fastapi.responses import JSONResponse
            return JSONResponse({"message": "x-api-version is required"}, status_code=400)
        return {"ok": True, "version": request.headers["x-api-version"]}

    @up.api_route("/{path:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE"])
    async def echo(request: Request) -> dict:
        body = (await request.body()).decode()
        auth = request.headers.get("authorization")
        return {
            "auth": auth,
            # treg masks an injected credential the answer quotes; this says which one arrived.
            "auth_sha256": auth_digest(auth) if auth else None,
            "headers": {k.lower(): v for k, v in request.headers.items()},
            "query": dict(request.query_params),
            "query_multi": request.query_params.multi_items(),  # preserves duplicate keys
            "body": body,
            "raw_path": request.scope.get("raw_path", b"").decode(),  # pre-decode bytes, for %2f fidelity asserts
            "raw_query": request.scope.get("query_string", b"").decode("latin-1"),
        }

    return up


async def seed_teams(*ids):
    """Create the teams these ids name, for rows a test seeds with a literal `org_id`: Postgres
    enforces the foreign key that SQLite ignores. The id sequence moves past them, so a team the
    test creates afterwards gets a fresh id."""
    from sqlalchemy import text
    from treg.infra import db as infra_db
    from treg.models import Org

    async with infra_db.session_maker() as db:
        for org_id in ids:
            if await db.get(Org, org_id) is None:
                db.add(Org(id=org_id, name=f"Team {org_id}", slug=f"seeded-team-{org_id}"))
        await db.flush()
        if not infra_db._is_sqlite:
            await db.execute(text(
                "SELECT setval(pg_get_serial_sequence('org', 'id'), (SELECT max(id) FROM org))"))
        await db.commit()


async def email_code(client, email):
    """Start the email sign-in and return the code the inbox gets: the dev code a local SQLite
    server shows, or else the one handed to the mail sender (Postgres never shows one)."""
    from unittest.mock import patch
    from treg import email as email_sender

    delivered = {}

    async def receive(email, code, **kwargs):
        delivered[email] = code

    with patch.object(email_sender, "send_otp", receive):
        started = await client.post("/auth/email/start", json={"email": email})
    assert started.status_code == 200, started.text
    return started.json().get("dev_code") or delivered[started.json()["email"]]


async def _verified_login(client, email):
    """Real OTP proof, on any database."""
    import httpx

    previous_cookies = httpx.Cookies(client.cookies)
    try:
        code = await email_code(client, email)
        proof = await client.post("/auth/email/verify", json={"email": email, "code": code})
        assert proof.status_code == 200, proof.text
        return proof
    finally:
        client.cookies = previous_cookies


async def verified_identity(client, email):
    return (await _verified_login(client, email)).json()["token"]


async def verified_session(client, email):
    """Browser credentials for an account action, overriding the client's default bearer."""
    proof = await _verified_login(client, email)
    return {"X-Treg-Token": "", "Cookie": f"treg_session={proof.cookies['treg_session']}"}


# The `aa` output experiment at 50/50, as `TREG_OUTPUT_EXPERIMENTS` carries it.
OUTPUT_AA = '{"aa": {"arms": {"a": 50, "b": 50}, "salt": "aa-test"}}'


async def verified_signup(client, *, json, headers=None, cookies=None):
    """Funded test identity through OTP and team creation, with fixture identity fields. `cookies`
    reach the team creation, where attribution is read."""
    import httpx
    from sqlmodel import select
    from treg.infra.db import session_maker
    from treg.models import User

    token = await verified_identity(client, json["email"])
    email = json["email"].strip().lower()
    response = await client.post("/orgs", json={"name": email},
        headers={**(headers or {}), "X-Treg-Token": token}, cookies=cookies)
    if response.status_code != 200:
        return response
    async with session_maker() as db:
        user = (await db.execute(select(User).where(User.email == email))).scalar_one()
        user_id = user.id
    return httpx.Response(response.status_code,
        json={**response.json(), "id": user_id, "email": email}, request=response.request)


async def delete_account(client, user_id, headers):
    """Delete an account the way staff do: suspend it and the teams it takes along, then carry out
    the plan. Returns the DELETE's response."""
    path = f"/admin/users/{user_id}"
    plan = (await client.get(f"{path}/deletion-plan", headers=headers)).json()
    for target in [path, *(f"/admin/orgs/{t['org_id']}" for t in plan["teams"])]:
        assert (await client.post(f"{target}/suspend", headers=headers, json={"value": True})).status_code == 200
    return await client.delete(path, headers=headers, params={"fingerprint": plan["fingerprint"]})


async def accept_with_code(client, *, json, headers=None):
    """Redeem an invite code the way an invitee does: prove the invited email, then accept."""
    session = await verified_session(client, json["email"])
    return await client.post("/invites/accept", json=json, headers={**(headers or {}), **session})


async def unproven_member(client, email):
    """A member with no inbox proof, as the invite-code door created them before it required one."""
    from treg.domain.identity import session as sess
    from treg.domain.identity import api_keys as managed_keys
    from treg.infra.db import session_maker
    from treg.models import Membership, Org, User

    org_id = (await client.get("/auth/me")).json()["org_id"]
    async with session_maker() as db:
        org = await db.get(Org, org_id)
        user = User(email=email)
        db.add(user)
        await db.flush()
        membership = Membership(user_id=user.id, org_id=org_id, role="member", token_hash="")
        db.add(membership)
        await db.flush()
        default = await managed_keys.ensure_default_key(db, membership, user)
        token = sess.make_identity(
            user.id, user.token_version, org=org.slug,
            key_generation=default.default_generation if default else None, scope=sess.TEAM_SCOPE,
        )
        await db.commit()
    return {"org": org.slug, "org_id": org_id, "role": "member", "token": token}


async def funded_user(client, email, *, micro=1_000_000):
    """A per-org token whose team holds `micro` on top of any signup credit.
    Returns the whole registration body, so `["token"]` and `["org_id"]` both work.
    """
    from treg.domain import money
    from treg.infra.db import session_maker

    body = (await verified_signup(client, json={"email": email})).json()
    async with session_maker() as db:
        await money.grant(db, body["org_id"], amount_micro=micro, kind="promotional")
        await db.commit()
    return body


def mcp_text_result(name: str, payload: dict) -> dict:
    """The text block a host shows, after checking that `structuredContent` (what a host may read
    instead) carries every key it does: the output schema silently drops an undeclared one."""
    result = payload.get("result") or {}
    content = result.get("content") or []
    if not (content and content[0].get("type") == "text"):
        return payload
    try:
        text = json.loads(content[0]["text"])
    except ValueError:
        return {"_text": content[0]["text"]}
    if isinstance(text, dict) and isinstance(result.get("structuredContent"), dict):
        dropped = {k for k, v in text.items() if v is not None} - set(result["structuredContent"])
        assert not dropped, f"{name}: structuredContent drops {sorted(dropped)}"
    return text


@contextlib.contextmanager
def statements_seen():
    """The SQL run inside the block, in order, lower case and on one line each."""
    from sqlalchemy import event

    from treg.infra import db as infra_db

    seen: list[str] = []

    def capture(conn, cursor, statement, parameters, context, executemany):
        seen.append(" ".join(statement.lower().split()))

    engine = infra_db._engine.sync_engine
    event.listen(engine, "before_cursor_execute", capture)
    try:
        yield seen
    finally:
        event.remove(engine, "before_cursor_execute", capture)


async def drain_background_writes():
    # Postgres needs a session-scoped event loop so asyncpg can safely pool connections. That also
    # lets fire-and-forget audit writes survive between tests, so drain both sides of reset_db():
    # before it, to keep an old write out of the new schema, and after the test, to finish its own.
    await audit.drain()
    # Same discipline for the archive's fire-and-forget recordings: a still-open recording
    # transaction from the PREVIOUS test blocks reset_db's DROP TABLE on Postgres (sqlite
    # forgives it) — the serial CI job hung exactly here, 5-minute faulthandler timeouts on
    # whichever archive test ran next (2026-08-28, twice).
    await archive.drain()
    # And the managed-key last-used writer: ids restart with every reset_db(), so a write or a
    # throttle claim left over from one test would land on, or suppress, the next test's key.
    await managed_keys.drain_last_used()
    managed_keys._last_used_claims.clear()
    # And a team's first free call: ids restart here too.
    from treg.application.call import first_free_call
    await first_free_call.drain()
    first_free_call._asked.clear()
    # And `treg host`'s background object deleter.
    await media_app.drain()
    # And the caller cache's reads, which go on when the request that asked is cancelled.
    await callers.drain()
    # And the team snapshot's.
    from treg.application.call import team_config
    await team_config.drain()
    # And overflow's budget corrections: one still being retried belongs to the test that made it.
    from treg.application.call import overflow_budget
    await overflow_budget.drain()
    writers = list(overflow_budget._writers.values())
    overflow_budget._writers.clear()
    for writer in writers:
        if writer.flusher is not None and not writer.flusher.done():
            writer.flusher.cancel()
            try:
                await writer.flusher
            except asyncio.CancelledError:
                pass


@pytest.fixture
def connections_held_here():
    """How many pooled connections the calling asyncio task holds right now, across every engine.

    `pool.checkedout()` counts the whole process: a background write (audit, a key's last-used
    stamp) holding a connection at that instant reads as the call's own, and on SQLite every engine
    is one pool. This counts only checkouts made by the task that asks."""
    from sqlalchemy import event
    from treg.infra.db import _engines

    held: dict[asyncio.Task | None, int] = {}

    def checkout(_dbapi, record, _proxy):
        task = record.info["held_by"] = asyncio.current_task()
        held[task] = held.get(task, 0) + 1

    def checkin(_dbapi, record):
        if "held_by" in record.info:
            task = record.info.pop("held_by")
            held[task] -= 1

    pools = {id(e.sync_engine.pool): e.sync_engine.pool for e in _engines}.values()
    for pool in pools:
        event.listen(pool, "checkout", checkout)
        event.listen(pool, "checkin", checkin)
    yield lambda: held.get(asyncio.current_task(), 0)
    for pool in pools:
        event.remove(pool, "checkout", checkout)
        event.remove(pool, "checkin", checkin)


@pytest.fixture(autouse=True)
async def _drain_around_each_test():
    """Every test starts and ends with no background write in flight. A fixture that calls
    reset_db() itself (many do) would otherwise race the previous test's audit rows: a call record
    committed between reset_db's delete of `callrecord` and its delete of `org` breaks the foreign
    key, and one that lands after the reset attaches to the next test's rewound ids. Autouse
    fixtures set up first and tear down last, so this brackets every other fixture's reset."""
    await drain_background_writes()
    yield
    await drain_background_writes()


@pytest.fixture
async def clients():
    # The archive report's 30s server-side cache would outlive this reset and serve the previous
    # test's numbers — clear it with the schema.
    from treg.routers import admin as admin_routes
    admin_routes._archive_report_cache.clear()
    await reset_db()
    await app.state.endpoint_observation_reader.reset()
    app.state.hook_hits = []  # webhook POSTs the upstream received (for alerting assertions)
    app.state.http = AsyncClient(transport=ASGITransport(app=make_upstream(app.state.hook_hits)), base_url="http://upstream")
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://registry") as c:
            r = await verified_signup(c, json={"email": "tim@superdesign.dev"})
            assert r.status_code == 200, r.text
            c.headers["X-Treg-Token"] = r.json()["token"]  # authed by default from here on
            yield c
    finally:
        await drain_background_writes()
        await app.state.http.aclose()


@pytest.fixture(autouse=True, scope="session")
def _catalog_seams():
    """The provider display names search matches ("people data labs") and the price a table is
    quoted at, wired as `create_app` wires them, for the tests that read the catalog without
    building an app."""
    from treg import bootstrap
    bootstrap.configure_provider_labels()
    bootstrap.configure_table_price()


@pytest.fixture(autouse=True)
def _reset_call_path_caches():
    """The call path keeps in-process copies of ratestore state (the capacity view: 'provider X is
    exhausted' for 60 s), the overflow route view and per-provider rate buckets. `reset_db()` wipes
    the tables, not process memory — so a test that relays a vendor 402 would otherwise leave the
    NEXT test's tier-4 call refused with a 503 it never asked for (CI, xdist worker gw3, 2026-08-28)."""
    def _clear() -> None:
        from treg.application import billing
        billing._above_until.clear()
        billing._refused_pending.clear()
        from treg.domain.capacity.view import view as capacity_view
        capacity_view.invalidate()
        capacity_view._states = {}
        capacity_view._locks = {}
        from treg.domain.capacity import marks as capacity_marks
        capacity_marks._last_probe.clear()
        from treg.domain.capacity.routes_view import view as routes_view
        routes_view.invalidate()
        routes_view._routes = []
        from treg.infra.upstream.limiter import limiter
        limiter.reset()
        from treg.application.call import keyslots
        keyslots._rotation.clear()
        from treg.application import review_targets
        review_targets.reset()
        from treg.application.call import suppression as call_suppression
        call_suppression.reset()
        # The shared store's in-process fallback (the review-invitation budget): org ids restart
        # with every reset_db(), so a counter left over would ration the NEXT test's team.
        from treg.infra import kv
        kv._store = None
        # Routed children's short-window health: a test that relays 5xx would otherwise skip that
        # child in the NEXT test's routed call.
        from treg.application.call import route_health
        route_health.reset()
        # Paid teams' admission facts: kept a minute, and org ids restart with every reset_db().
        from treg.application.call import admission
        admission.reset()
        # Who a key is, for the hub's lists: remembered a minute, and keys repeat across resets.
        from treg.routers import hub_gate
        hub_gate._readers.clear()
        # Who a token is, for the call road: ids and tokens repeat across resets.
        callers.clear()
        # And a team's setup, checked by a version that restarts with every reset_db().
        from treg.application.call import team_config
        team_config.clear()
        # The catalog's agent verdicts: a cached fold of callreview, which reset_db() empties.
        from treg.application import feedback
        feedback.forget_endpoint_verdicts()
        # Who a credential is, for the catalog's daily free numbers: kept a minute on the app. A test
        # may have put a bare ASGI function in `treg.api.app`, which has no state.
        from treg.api import app as registry_app
        if (state := getattr(registry_app, "state", None)) is not None:
            state._state.pop("sponsored_callers", None)
    _clear()
    yield
    _clear()


@pytest.fixture
def call_error_lines(caplog):
    """`call_error_lines()` is every `call_error` line logged so far, parsed (call_errors.py)."""
    from treg.application.call import call_errors

    caplog.set_level(logging.INFO, logger=call_errors.log.name)
    call_errors.log.addHandler(caplog.handler)
    try:
        yield lambda: [json.loads(r.getMessage().split(" ", 1)[1]) for r in caplog.records
                       if r.name == call_errors.log.name and r.getMessage().startswith("call_error ")]
    finally:
        call_errors.log.removeHandler(caplog.handler)


@pytest.fixture
def posthog_events(monkeypatch):
    """The PostHog mirror, switched on for one test with its POST stubbed. `await posthog_events()`
    drains the queue and returns every `tool_called` event the server would have batched out, so a
    test can assert on the product-analytics shape of a call without the two-second flush timer."""
    from treg import analytics
    from treg.config import get_settings
    from treg.infra import provider_call_minutes

    monkeypatch.setattr(get_settings(), "posthog_key", "phc_test_suite", raising=False)
    sent: list[dict] = []

    async def _keep(batch):
        sent.extend(batch)

    monkeypatch.setattr(analytics, "_post", _keep)
    analytics._queue.clear()
    provider_call_minutes._minutes.clear()

    async def collect(event: str = "tool_called") -> list[dict]:
        await analytics.drain()
        return [e for e in sent if e["event"] == event]

    yield collect
    analytics._queue.clear()
    provider_call_minutes._minutes.clear()


@pytest.fixture(autouse=True)
def _empty_prepared_tools_lists():
    """`tools/list` answers are kept for the life of a process, where the registered tools never
    change. A test that swaps them would otherwise leave its list to the next one."""
    from treg import mcp
    mcp._prepared_tools_list.ready.clear()


@pytest.fixture(autouse=True)
def _no_ambient_treg_identity(monkeypatch):
    """A dev machine may carry a per-agent identity in its environment (TREG_TOKEN et al — the
    'Scope this agent' setup persists them into the coding agent's global env, and the CLI lets
    them beat any config). The suite must not change behavior because of who is running it."""
    for var in ("TREG_TOKEN", "TREG_ORG", "TREG_URL", "TREG_CLIENT"):
        monkeypatch.delenv(var, raising=False)


@pytest.fixture
def kitt_on(monkeypatch):
    from treg.config import get_settings
    monkeypatch.setenv('TREG_PLATFORM_KEY_TRYKITT', 'TEST-KITT-KEY')
    monkeypatch.setenv('TREG_PLATFORM_PROVIDERS', 'trykitt')
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


# ---- ContactOut ----

@pytest.fixture
def contactout_platform(monkeypatch):
    monkeypatch.setenv("TREG_PLATFORM_KEY_CONTACTOUT", "PLATFORM-TEST")
    monkeypatch.setenv("TREG_PLATFORM_ACCOUNTS", json.dumps({"contactout": {
        "work-email": {"platform_key_contactout": "PLATFORM-WORK-TEST"},
        "hashed": {"platform_key_contactout": "PLATFORM-HASHED-TEST"}}}))
    monkeypatch.setenv("TREG_PLATFORM_PROVIDERS", "contactout")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.hookimpl(tryfirst=True)
def pytest_runtest_setup(item):
    """Every test starts from settings read from the environment as it is now. `get_settings` is
    cached for the process, and `monkeypatch` restores a test's environment only after its other
    fixtures tore down, so settings a test cached under its own variables (`TREG_HUB_ENABLED=1`)
    would otherwise serve the next test in the same worker."""
    get_settings.cache_clear()


_SESSION_CWD = os.getcwd()


@pytest.hookimpl(wrapper=True)
def pytest_runtest_teardown(item, nextitem):
    """Every test ends in the directory the run started in. A test that changes it (a bare
    `os.chdir`, or product code that chdirs while a stub stands in for `exec`) makes later tests
    fail on relative paths, far from the cause and only in some orders. Runs after every fixture
    has torn down, so `monkeypatch.chdir` restores first; the leaking test errors here instead."""
    result = yield
    if os.getcwd() != _SESSION_CWD:
        leaked = os.getcwd()
        os.chdir(_SESSION_CWD)
        raise AssertionError(f"{item.nodeid} left the working directory at {leaked}; "
                             "use monkeypatch.chdir so it is restored")
    return result


def pytest_collection_modifyitems(config, items):
    """`TREG_TEST_SHARD=k/n` keeps one of n disjoint shards of the collected tests, so CI can split
    the suite across machines. A test's shard follows from its id alone, so every xdist worker and
    every machine agrees, and the shards together are exactly the suite."""
    shard = os.environ.get("TREG_TEST_SHARD", "")
    if not shard:
        return
    k, n = (int(part) for part in shard.split("/"))
    if not 1 <= k <= n:
        raise pytest.UsageError(f"TREG_TEST_SHARD={shard}: want k/n with 1 <= k <= n")
    import zlib

    kept, dropped = [], []
    for item in items:
        (kept if zlib.crc32(item.nodeid.encode()) % n == k - 1 else dropped).append(item)
    if dropped:
        config.hook.pytest_deselected(items=dropped)
        items[:] = kept


def stub_mcp_calls(monkeypatch, respond) -> list:
    """Answer MCP's call tools without the call road. `respond(request)` gets the `httpx.Request`
    a tool built and returns the `httpx.Response` the road would have answered, or a
    `(response, outcome)` pair. Returns the calls seen, each with its `request`, the `client`
    attribution it ran with, its `slug` and the call `variant`."""
    import inspect
    from types import SimpleNamespace

    from treg import mcp, mcp_calls

    seen = []

    async def run(token, grant, request, *, client_name, invites=False, variant=None, audio_limit=0):
        seen.append(SimpleNamespace(request=request, slug=grant.team, variant=variant,
                                    client=mcp._client_info(token, client_name=client_name, invites=invites)))
        answer = respond(request)
        if inspect.isawaitable(answer):
            answer = await answer
        response, outcome = answer if isinstance(answer, tuple) else (answer, {})
        return mcp_calls.Reply(response, outcome)

    monkeypatch.setattr(mcp, "_run_call", run)
    return seen


def link_answers(response) -> bool:
    """A page answers here, or it moved to the site in front of treg.to."""
    return response.status_code == 200 or (
        response.status_code == 301 and response.headers["location"].startswith("https://treg.to/"))
