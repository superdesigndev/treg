"""Email one-time-code login — the third identity door (alongside GitHub OAuth + per-org token).

Proving an email == login; first proof registers (creates a personal org). Dev mode returns the
code so dummy emails are testable without a mail sender.
"""

from __future__ import annotations

import pytest
from httpx import ASGITransport, AsyncClient

from treg.api import app
from treg.config import get_settings
from treg.infra.db import reset_db
from conftest import email_code


@pytest.fixture
async def client():
    await reset_db()
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://registry",
        headers={"ngrok-skip-browser-warning": "1", "X-Treg-Key-Protocol": "1"},
    ) as c:
        yield c


async def _otp_login(c: AsyncClient, email: str) -> str:
    code = await email_code(c, email)
    r = await c.post("/auth/email/verify", json={"email": email, "code": code})
    assert r.status_code == 200, r.text
    return r.json()["token"]


async def test_first_login_registers_user_with_no_org_then_reuses_identity(client):
    tok = await _otp_login(client, "neo@matrix.io")
    orgs = (await client.get("/orgs", headers={"X-Treg-Token": tok})).json()
    assert orgs == []  # no auto personal org — the user names + creates their first team next

    await _otp_login(client, "neo@matrix.io")  # second time = login, not a new user
    orgs2 = (await client.get("/orgs", headers={"X-Treg-Token": tok})).json()
    assert orgs2 == []  # still no duplicate user; still zero orgs until they create one


async def test_verify_rejects_wrong_and_unknown_code(client):
    await client.post("/auth/email/start", json={"email": "trinity@matrix.io"})
    bad = await client.post("/auth/email/verify", json={"email": "trinity@matrix.io", "code": "000000"})
    assert bad.status_code == 401
    unknown = await client.post("/auth/email/verify", json={"email": "nobody@x.io", "code": "123456"})
    assert unknown.status_code == 401


async def test_code_is_one_time(client):
    email = "morpheus@matrix.io"
    code = await email_code(client, email)
    ok = await client.post("/auth/email/verify", json={"email": email, "code": code})
    assert ok.status_code == 200
    replay = await client.post("/auth/email/verify", json={"email": email, "code": code})
    assert replay.status_code == 401  # consumed on first use


async def test_start_is_rate_limited_per_email(client):
    from treg.routers.auth import OTP_START_MAX_PER_EMAIL
    email = "flood@matrix.io"
    for _ in range(OTP_START_MAX_PER_EMAIL):
        assert (await client.post("/auth/email/start", json={"email": email})).status_code == 200
    blocked = await client.post("/auth/email/start", json={"email": email})
    assert blocked.status_code == 429  # the (N+1)th code request for one inbox is refused (email-bomb guard)


async def test_start_is_rate_limited_per_ip(client):
    from treg.routers.auth import OTP_START_MAX_PER_IP
    for i in range(OTP_START_MAX_PER_IP):  # distinct emails so the per-email cap never trips first
        assert (await client.post("/auth/email/start", json={"email": f"u{i}@matrix.io"})).status_code == 200
    blocked = await client.post("/auth/email/start", json={"email": "late@matrix.io"})
    assert blocked.status_code == 429  # a fresh inbox is blocked purely by the per-IP cap


async def test_dev_mode_off_hides_the_code(client):
    get_settings.cache_clear()
    settings = get_settings()
    object.__setattr__(settings, "email_dev_mode", False)
    try:
        r = (await client.post("/auth/email/start", json={"email": "a@b.io"})).json()
        assert r["sent"] is True and "dev_code" not in r
    finally:
        object.__setattr__(settings, "email_dev_mode", True)
        get_settings.cache_clear()


async def test_signup_tracking_only_after_new_identity_not_login_or_bad_code(client, monkeypatch):
    from treg import analytics
    events = []
    monkeypatch.setattr(analytics, "capture", lambda *a, **k: events.append((a, k)))
    client.cookies.set("treg_entry_surface", "arena")
    email = "tracking@example.test"
    code = await email_code(client, email)
    assert (await client.post("/auth/email/verify", json={"email": email, "code": "wrong"})).status_code == 401
    assert events == []
    assert (await client.post("/auth/email/verify", json={"email": email, "code": code})).status_code == 200
    await _otp_login(client, email)
    signups = [a for a, _ in events if a[1] == "signup_completed"]
    assert len(signups) == 1
    assert signups[0] == (email, "signup_completed",
                          {"signup_method": "email", "entry_surface": "arena", "client": "cli"})


@pytest.mark.parametrize(("headers", "body", "expected"), [
    ({"X-Treg-Key-Protocol": "1"}, {}, "cli"),
    ({"X-Treg-Key-Protocol": "0", "User-Agent": "Mozilla/5.0"}, {"cli_pairing": True}, "cli_browser"),
    ({"X-Treg-Key-Protocol": "0", "User-Agent": "Mozilla/5.0"}, {}, "browser"),
])
async def test_signup_records_which_client_signed_up(client, monkeypatch, headers, body, expected):
    from treg import analytics
    events = []
    monkeypatch.setattr(analytics, "capture", lambda *a, **k: events.append(a))
    email = f"client-{expected}@example.test"
    code = await email_code(client, email)
    verify = await client.post("/auth/email/verify", json={"email": email, "code": code, **body}, headers=headers)
    assert verify.status_code == 200
    (signup,) = [a for a in events if a[1] == "signup_completed"]
    assert signup[2]["client"] == expected


async def test_social_signup_tracking_reuses_same_new_user_rule(client, monkeypatch):
    from treg import analytics
    from treg.application.auth import _provision_social_user
    method = "github"
    events = []
    monkeypatch.setattr(analytics, "capture", lambda *a, **k: events.append(a))
    await _provision_social_user("social@example.test", "unused", method, "arena")
    await _provision_social_user("social@example.test", "unused", method, "arena")
    assert len(events) == 1
    assert events[0][1:] == ("signup_completed",
                             {"signup_method": method, "entry_surface": "arena", "client": "browser"})


REVIEWER = "reviewer@example.com"
REVIEWER_CODE = "40718293561728394056"


@pytest.fixture
def fixed_code(monkeypatch):
    import hashlib
    digest = hashlib.sha256(REVIEWER_CODE.encode()).hexdigest()
    monkeypatch.setattr(get_settings(), "fixed_login_codes", f"Reviewer@Example.com={digest}")


async def test_designated_account_signs_in_with_its_fixed_code_and_nothing_is_sent(
    client, fixed_code, monkeypatch,
):
    from treg import email as email_sender
    sent: list[str] = []

    async def record(email, code, **_):
        sent.append(email)

    monkeypatch.setattr(get_settings(), "email_dev_mode", False)
    monkeypatch.setattr(email_sender, "send_otp", record)
    for _ in range(2):  # the same code works on every sign-in, not once
        start = await client.post("/auth/email/start", json={"email": REVIEWER})
        assert start.status_code == 200 and "dev_code" not in start.json()
        ok = await client.post("/auth/email/verify", json={"email": REVIEWER, "code": REVIEWER_CODE})
        assert ok.status_code == 200, ok.text
    assert sent == []  # a designated account has no inbox, so no code is ever mailed

    await client.post("/auth/email/start", json={"email": "someone@matrix.io"})
    assert sent == ["someone@matrix.io"]  # every other email still gets its emailed code


async def test_designated_account_keeps_the_attempt_limit(client, fixed_code):
    await client.post("/auth/email/start", json={"email": REVIEWER})
    from treg.application.auth import MAX_OTP_ATTEMPTS
    for _ in range(MAX_OTP_ATTEMPTS):
        bad = await client.post("/auth/email/verify", json={"email": REVIEWER, "code": "123456"})
        assert bad.status_code == 401
    # The issued code is spent after the allowed wrong guesses, so even the right code needs a new start.
    spent = await client.post("/auth/email/verify", json={"email": REVIEWER, "code": REVIEWER_CODE})
    assert spent.status_code == 401
    await client.post("/auth/email/start", json={"email": REVIEWER})
    ok = await client.post("/auth/email/verify", json={"email": REVIEWER, "code": REVIEWER_CODE})
    assert ok.status_code == 200


def test_fixed_login_codes_refuses_a_malformed_entry():
    from pydantic import ValidationError
    from treg.config import Settings
    with pytest.raises(ValidationError):
        Settings(fixed_login_codes="reviewer@example.com=not-a-sha256")
    with pytest.raises(ValidationError):
        Settings(fixed_login_codes="reviewer@example.com")


async def test_an_exempt_address_keeps_the_per_email_cap(client, monkeypatch):
    from treg.routers.auth import OTP_START_MAX_PER_EMAIL, OTP_START_MAX_PER_IP
    monkeypatch.setattr(get_settings(), "rate_limit_exempt_ips", "127.0.0.1")
    for i in range(OTP_START_MAX_PER_IP + 1):  # past the per-IP cap, every inbox fresh
        assert (await client.post("/auth/email/start", json={"email": f"u{i}@matrix.io"})).status_code == 200
    for _ in range(OTP_START_MAX_PER_EMAIL):
        assert (await client.post("/auth/email/start", json={"email": "one@matrix.io"})).status_code == 200
    assert (await client.post("/auth/email/start", json={"email": "one@matrix.io"})).status_code == 429


async def test_email_cli_and_invite_signups_stamp_person_email_in_posthog(client, posthog_events):
    owner_tok = await _otp_login(client, "owner-ph@example.test")
    org_resp = await client.post("/orgs", json={"name": "ph-team"}, headers={"X-Treg-Token": owner_tok})
    assert org_resp.status_code == 200, org_resp.text
    org = org_resp.json()
    invite_resp = await client.post(
        f"/orgs/{org['org_id']}/invites",
        json={"email": "invitee-ph@example.test", "role": "member"},
        headers={"X-Treg-Token": org["token"]},
    )
    assert invite_resp.status_code == 200, invite_resp.text
    invite = invite_resp.json()

    for email, headers, body in (
        ("browser-ph@example.test", {"X-Treg-Key-Protocol": "0", "User-Agent": "Mozilla/5.0"}, {}),
        ("cli-ph@example.test", {"X-Treg-Key-Protocol": "1"}, {}),
        ("cli-browser-ph@example.test", {"X-Treg-Key-Protocol": "0", "User-Agent": "Mozilla/5.0"}, {"cli_pairing": True}),
        ("invitee-ph@example.test", {"X-Treg-Key-Protocol": "1"}, {}),
    ):
        code = await email_code(client, email)
        verify = await client.post("/auth/email/verify", json={"email": email, "code": code, **body}, headers=headers)
        assert verify.status_code == 200
        if email == "invitee-ph@example.test":
            joined = await client.post(
                "/invites/accept",
                json={"code": invite["code"]},
                headers={"X-Treg-Token": verify.json()["token"]},
            )
            assert joined.status_code == 200

    signups = await posthog_events("signup_completed")
    by_email = {e["distinct_id"]: e["properties"] for e in signups}
    for email in (
        "owner-ph@example.test",
        "browser-ph@example.test",
        "cli-ph@example.test",
        "cli-browser-ph@example.test",
        "invitee-ph@example.test",
    ):
        props = by_email[email]
        assert props["$process_person_profile"] is True
        assert props["$geoip_disable"] is True
        assert props["$set"] == {"email": email}


async def test_fallback_available_flag_absent_when_not_configured(client):
    """When otp_fallback_from is not set, fallback_available should be absent."""
    r = await client.post("/auth/email/start", json={"email": "user@example.test"})
    assert r.status_code == 200
    data = r.json()
    assert data["sent"] is True
    assert "fallback_available" not in data or data.get("fallback_available") is False


async def test_fallback_available_flag_present_when_configured(client, monkeypatch):
    """When otp_fallback_from is configured, fallback_available should be True."""
    monkeypatch.setattr(get_settings(), "otp_fallback_from", "treg <no-reply@treg.io>")
    r = await client.post("/auth/email/start", json={"email": "user2@example.test"})
    assert r.status_code == 200
    data = r.json()
    assert data["fallback_available"] is True


async def test_fallback_sender_returned_when_fallback_requested(client, monkeypatch):
    """When fallback=true and otp_fallback_from is configured, fallback_sender is returned."""
    monkeypatch.setattr(get_settings(), "otp_fallback_from", "treg <no-reply@treg.io>")
    r = await client.post("/auth/email/start", json={"email": "user3@example.test", "fallback": True})
    assert r.status_code == 200
    data = r.json()
    assert data["fallback_available"] is True
    assert data["fallback_sender"] == "no-reply@treg.io"


async def test_fallback_sender_absent_when_fallback_not_requested(client, monkeypatch):
    """When fallback=false (default), fallback_sender is not returned."""
    monkeypatch.setattr(get_settings(), "otp_fallback_from", "treg <no-reply@treg.io>")
    r = await client.post("/auth/email/start", json={"email": "user4@example.test"})
    assert r.status_code == 200
    data = r.json()
    assert "fallback_sender" not in data


async def test_fallback_true_with_no_config_works_normally(client):
    """When fallback=true but otp_fallback_from is not set, it falls back to normal send."""
    r = await client.post("/auth/email/start", json={"email": "user5@example.test", "fallback": True})
    assert r.status_code == 200
    data = r.json()
    assert data["sent"] is True
    assert "fallback_sender" not in data or data.get("fallback_sender") == ""


async def test_fallback_code_works_for_verification(client, monkeypatch):
    """The OTP sent via fallback sender can be verified normally."""
    from treg import email as email_sender

    delivered = {}

    async def capture_send(email, code, ttl_minutes=10, *, fallback=False):
        delivered[email] = code
        return True

    monkeypatch.setattr(get_settings(), "otp_fallback_from", "treg <no-reply@treg.io>")
    monkeypatch.setattr(email_sender, "send_otp", capture_send)

    email = "user6@example.test"
    r = await client.post("/auth/email/start", json={"email": email, "fallback": True})
    assert r.status_code == 200
    data = r.json()
    # On Postgres, dev_code is not exposed; get from the captured send instead
    code = data.get("dev_code") or delivered.get(email)
    assert code, "code should be delivered via send_otp or dev_code"

    verify = await client.post("/auth/email/verify", json={"email": email, "code": code})
    assert verify.status_code == 200
