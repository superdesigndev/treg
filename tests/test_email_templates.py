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


async def _otp_sends(monkeypatch, *, retry: bool, accepted: bool = True, sender: str = "t <n@codes.test>",
                     to: str = "a@example.com", first_domains: str = ""):
    monkeypatch.setattr(email.get_settings(), "otp_retry_first_domains", first_domains)
    monkeypatch.setattr(email.get_settings(), "otp_retry_from", sender)
    monkeypatch.setattr(email.get_settings(), "otp_retry_resend_api_key", "re_otp")
    sends: list[tuple[str, str]] = []

    async def capture(to, subject, html, text, *, sender="", api_key="", **kw):
        assert "482913" in subject and "482913" in html and "482913" in text
        sends.append((sender, api_key))
        return accepted or not sender

    monkeypatch.setattr(email, "_send", capture)
    assert await email.send_otp(to, "482913", retry=retry)
    return sends


async def test_only_a_retried_sign_in_code_uses_the_retry_sender(monkeypatch):
    assert await _otp_sends(monkeypatch, retry=False) == [("", "")]
    assert await _otp_sends(monkeypatch, retry=True) == [("t <n@codes.test>", "re_otp")]
    # A key without a From must not be paired with `email_from`: Resend refuses it for that domain.
    assert await _otp_sends(monkeypatch, retry=True, sender="") == [("", "")]


async def test_a_refused_retry_sender_falls_back_to_the_default_one(monkeypatch):
    sends = await _otp_sends(monkeypatch, retry=True, accepted=False)
    assert sends == [("t <n@codes.test>", "re_otp"), ("", "")]


@pytest.mark.parametrize("to, alternate", [
    ("a@alias.test", True), ("a@Alias.Test", True), ("a@mail.test", True),
    ("a@example.com", False), ("a@notalias.test", False), ("a@sub.alias.test", False),
])
async def test_a_first_code_to_a_listed_domain_uses_the_retry_sender(monkeypatch, to, alternate):
    sends = await _otp_sends(monkeypatch, retry=False, to=to, first_domains=" alias.test, MAIL.test,")
    assert sends == [("t <n@codes.test>", "re_otp") if alternate else ("", "")]


async def test_a_listed_domain_still_gets_its_code_without_a_working_retry_sender(monkeypatch):
    listed = {"retry": False, "to": "a@alias.test", "first_domains": "alias.test"}
    assert await _otp_sends(monkeypatch, sender="", **listed) == [("", "")]
    assert await _otp_sends(monkeypatch, accepted=False, **listed) == [("t <n@codes.test>", "re_otp"), ("", "")]


async def test_the_sign_in_code_email_links_to_no_domain(sent):
    await email.send_otp("a@example.com", "482913")
    (html,) = sent
    assert not re.search(r"https?://|src=|href=", html)
