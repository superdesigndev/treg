"""Transactional mail keeps its fills in clients that rewrite inline CSS.

Gmail strips the `background` shorthand from mail it relays while keeping `background-color` and
`bgcolor`; the invite's white "Sign in & accept" label was then drawn on white. Every fill must be
spelled in the surviving forms, and the button's white label must sit on a cell that keeps one.
"""
from __future__ import annotations

import re

import pytest

from treg import email


@pytest.fixture
def sent(monkeypatch):
    out: list[str] = []

    async def capture(to, subject, html, text, **kw):
        out.append(html)
        return True

    monkeypatch.setattr(email, "_send", capture)
    return out


async def _every_template() -> None:
    await email.send_otp("a@example.com", "482913")
    await email.send_invite("a@example.com", "tom@example.com", "Team", "member", "inv_x", "tok")
    await email.send_invite("a@example.com", "tom@example.com", "Team", "member", "inv_x", "tok",
                            shared="the skill “slides”")
    await email.send_topup_receipt("a@example.com", "Team", 20_000_000, 23_000_000, bonus_micro=2_000_000)
    await email.send_topup_receipt("a@example.com", "Team", 20_000_000, 23_000_000, auto=True)
    for reason in ("authentication_required", "max_attempts", "no_card", "stripe_unconfirmed"):
        await email.send_autotopup_disabled("a@example.com", "Team", reason)
    await email.send_autotopup_blocked("a@example.com", "Team", "monthly_cap", "monthly cap", sender="t <d@t.to>")


async def test_no_template_uses_the_background_shorthand(sent):
    await _every_template()
    assert sent
    for html in sent:
        assert not re.search(r"[;\"']\s*background\s*:", html), html


async def test_the_white_button_label_sits_on_a_cell_that_keeps_its_fill(sent):
    await email.send_invite("a@example.com", "tom@example.com", "Team", "member", "inv_x", "tok")
    (html,) = sent
    cell = re.search(r'<td bgcolor="(#[0-9a-f]{6})" style="background-color:(#[0-9a-f]{6})[^"]*">'
                     r'<a [^>]*background-color:(#[0-9a-f]{6})[^>]*color:#ffffff[^>]*>Sign in', html)
    assert cell and set(cell.groups()) == {email._INK}


@pytest.mark.parametrize("reason,says", [
    ("max_attempts:card_declined", "the card was declined too many times in a row"),
    ("authentication_required", "your bank asked for verification"),
    ("some_new_code", "of a payment problem"),
])
async def test_the_auto_topup_off_email_never_prints_the_stored_code(monkeypatch, reason, says):
    parts: list[str] = []

    async def capture(to, subject, html, text, **kw):
        parts.extend((html, text))
        return True

    monkeypatch.setattr(email, "_send", capture)
    await email.send_autotopup_disabled("a@example.com", "Team", reason)
    assert len(parts) == 2
    for part in parts:
        assert says in part and reason not in part


def test_otp_fallback_enabled_false_when_not_configured(monkeypatch):
    from treg.config import get_settings
    get_settings.cache_clear()
    monkeypatch.setattr(get_settings(), "otp_fallback_from", "")
    assert email.otp_fallback_enabled() is False


def test_otp_fallback_enabled_true_when_configured(monkeypatch):
    from treg.config import get_settings
    get_settings.cache_clear()
    monkeypatch.setattr(get_settings(), "otp_fallback_from", "treg <no-reply@treg.io>")
    assert email.otp_fallback_enabled() is True


def test_otp_fallback_address_extracts_email_from_display_name(monkeypatch):
    from treg.config import get_settings
    get_settings.cache_clear()
    monkeypatch.setattr(get_settings(), "otp_fallback_from", "treg <no-reply@treg.io>")
    assert email.otp_fallback_address() == "no-reply@treg.io"


def test_otp_fallback_address_returns_bare_email(monkeypatch):
    from treg.config import get_settings
    get_settings.cache_clear()
    monkeypatch.setattr(get_settings(), "otp_fallback_from", "no-reply@treg.io")
    assert email.otp_fallback_address() == "no-reply@treg.io"


def test_otp_fallback_address_empty_when_not_configured(monkeypatch):
    from treg.config import get_settings
    get_settings.cache_clear()
    monkeypatch.setattr(get_settings(), "otp_fallback_from", "")
    assert email.otp_fallback_address() == ""


async def test_send_otp_uses_fallback_sender_when_requested(monkeypatch):
    from treg.config import get_settings
    get_settings.cache_clear()
    monkeypatch.setattr(get_settings(), "otp_fallback_from", "treg <no-reply@treg.io>")
    monkeypatch.setattr(get_settings(), "otp_fallback_resend_api_key", "re_fallback_123")

    captured: list[dict] = []

    async def capture(to, subject, html, text, *, sender="", api_key="", **kw):
        captured.append({"to": to, "sender": sender, "api_key": api_key})
        return True

    monkeypatch.setattr(email, "_send", capture)
    await email.send_otp("user@example.com", "123456", fallback=True)

    assert len(captured) == 1
    assert captured[0]["sender"] == "treg <no-reply@treg.io>"
    assert captured[0]["api_key"] == "re_fallback_123"


async def test_send_otp_uses_default_sender_when_fallback_false(monkeypatch):
    from treg.config import get_settings
    get_settings.cache_clear()
    monkeypatch.setattr(get_settings(), "otp_fallback_from", "treg <no-reply@treg.io>")

    captured: list[dict] = []

    async def capture(to, subject, html, text, *, sender="", api_key="", **kw):
        captured.append({"sender": sender, "api_key": api_key})
        return True

    monkeypatch.setattr(email, "_send", capture)
    await email.send_otp("user@example.com", "123456", fallback=False)

    assert len(captured) == 1
    assert captured[0]["sender"] == ""
    assert captured[0]["api_key"] == ""


async def test_send_otp_fallback_uses_main_key_when_no_fallback_key(monkeypatch):
    from treg.config import get_settings
    get_settings.cache_clear()
    monkeypatch.setattr(get_settings(), "otp_fallback_from", "treg <no-reply@treg.io>")
    monkeypatch.setattr(get_settings(), "otp_fallback_resend_api_key", "")
    monkeypatch.setattr(get_settings(), "resend_api_key", "re_main_123")

    captured: list[dict] = []

    async def capture(to, subject, html, text, *, sender="", api_key="", **kw):
        captured.append({"sender": sender, "api_key": api_key})
        return True

    monkeypatch.setattr(email, "_send", capture)
    await email.send_otp("user@example.com", "123456", fallback=True)

    assert len(captured) == 1
    assert captured[0]["sender"] == "treg <no-reply@treg.io>"
    assert captured[0]["api_key"] == "re_main_123"
