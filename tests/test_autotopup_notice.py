"""The owner of a team its own auto top-up settings refuse hears which setting holds the refill: at
most once every two days, at most five times while the team changes none of its own choices, never
when the team chose auto top-up off, and not at all until ops sets the sender."""

from __future__ import annotations

import argparse
import json

import httpx
import pytest

from treg import email, worker
from treg.application import autotopup_notice as notice
from treg.application import autotopup_watch as watch
from treg.config import get_settings
from treg.infra import db as infra_db
from treg.infra import slack
from treg.infra.db import reset_db

H = 3600


@pytest.fixture
async def sent(monkeypatch):
    await reset_db()
    s = get_settings()
    monkeypatch.setattr(s, "autotopup_blocked_email_from", "treg <dev@updates.treg.to>", raising=False)
    monkeypatch.setattr(s, "autotopup_blocked_email_reply_to", "dev@treg.to", raising=False)
    monkeypatch.setattr(s, "autotopup_blocked_resend_api_key", "re_own", raising=False)
    out: list[dict] = []

    async def send(to, org_name, limit, detail, **kw):
        out.append({"to": to, "limit": limit, "detail": detail, **kw})
        return True

    monkeypatch.setattr(email, "send_autotopup_blocked", send)
    return out


def _blocked(org_id: int = 7, *, choices: str = "a", **kw) -> watch.Blocked:
    fields = dict(org_id=org_id, name="Acme", owner_email="owner@acme.dev", limit=watch.LIMIT_MONTHLY_CAP,
                  detail="monthly cap: $100.00 of $100.00 auto top-up used this month", refused_last_hour=30,
                  refused_hour_before=0, spent_last_hour_micro=0, settled_last_hour=0, balance_micro=0,
                  choices=choices)
    return watch.Blocked(**{**fields, **kw})


async def test_off_until_the_sender_is_set(sent, monkeypatch):
    monkeypatch.setattr(get_settings(), "autotopup_blocked_email_from", "", raising=False)
    assert type(get_settings()).model_fields["autotopup_blocked_email_from"].default == ""
    assert (await notice.email_owners([_blocked()]))["sent"] == 0 and sent == []


async def test_at_most_once_every_two_days(sent):
    t = 1_000_000.0
    assert (await notice.email_owners([_blocked()], now=t))["sent"] == 1
    assert (await notice.email_owners([_blocked()], now=t + 47 * H))["sent"] == 0
    assert (await notice.email_owners([_blocked()], now=t + 48 * H))["sent"] == 1
    assert len(sent) == 2
    assert sent[0]["sender"] == "treg <dev@updates.treg.to>" and sent[0]["reply_to"] == "dev@treg.to"
    assert sent[0]["api_key"] == "re_own" and "$100.00 of $100.00" in sent[0]["detail"]


async def test_stops_after_five_without_action_and_starts_again_when_the_team_acts(sent):
    t = 1_000_000.0
    for i in range(7):
        await notice.email_owners([_blocked()], now=t + i * 48 * H)
    assert len(sent) == notice.MAX_UNANSWERED == 5
    changed = _blocked(choices="b")
    assert (await notice.email_owners([changed], now=t + 7 * 48 * H))["sent"] == 1
    assert (await notice.email_owners([changed], now=t + 7 * 48 * H + H))["sent"] == 0  # spacing still holds
    assert len(sent) == 6


async def test_a_team_that_chose_auto_top_up_off_gets_nothing(sent):
    out = await notice.email_owners([_blocked(limit=watch.LIMIT_OFF, chosen_by_team=True),
                                     _blocked(8, limit=watch.LIMIT_REFILL_DUE)])
    assert out["sent"] == 0 and sent == []


async def test_a_failed_send_does_not_count(sent, monkeypatch):
    working = email.send_autotopup_blocked

    async def down(*a, **kw):
        return False

    monkeypatch.setattr(email, "send_autotopup_blocked", down)
    for _ in range(6):
        assert (await notice.email_owners([_blocked()]))["failed"] == 1
    monkeypatch.setattr(email, "send_autotopup_blocked", working)
    assert (await notice.email_owners([_blocked()]))["sent"] == 1 and len(sent) == 1


async def test_the_shared_key_is_used_only_for_a_sender_on_treg_to(sent, monkeypatch):
    s = get_settings()
    monkeypatch.setattr(s, "autotopup_blocked_resend_api_key", "", raising=False)
    monkeypatch.setattr(s, "resend_api_key", "re_shared", raising=False)
    assert (await notice.email_owners([_blocked()]))["sent"] == 0
    monkeypatch.setattr(s, "autotopup_blocked_email_from", "treg <dev@treg.to>", raising=False)
    assert (await notice.email_owners([_blocked()]))["sent"] == 1 and sent[0]["api_key"] == "re_shared"


async def test_an_email_failure_never_stops_the_slack_post(sent, monkeypatch, capsys):
    async def found(**kw):
        return [_blocked()]

    async def boom(*a, **kw):
        raise RuntimeError("resend down")

    async def schema_ok():
        return None

    posted: list[str] = []

    async def post(url, text, **kw):
        posted.append(text)

    monkeypatch.setattr(get_settings(), "ops_slack_webhook_url", "https://hooks.slack.test/ops", raising=False)
    monkeypatch.setattr(infra_db, "verify_db", schema_ok)
    monkeypatch.setattr(watch, "find_blocked", found)
    monkeypatch.setattr(email, "send_autotopup_blocked", boom)
    monkeypatch.setattr(slack, "post", post)
    assert await worker._billing_autotopup_blocked(argparse.Namespace(min_refusals=20, digest_hour=0)) == 0
    assert len(posted) == 1
    assert "resend down" in json.loads(capsys.readouterr().err.strip().splitlines()[-1])["owner_emails"]["error"]


async def test_send_adds_reply_to_only_when_given(monkeypatch):
    bodies: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        return httpx.Response(200, json={"id": "x"})

    real = httpx.AsyncClient
    monkeypatch.setattr(email.httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler)))
    monkeypatch.setattr(get_settings(), "resend_api_key", "re_shared", raising=False)
    assert await email._send("a@x.dev", "s", "<p>h</p>", "t")
    assert await email._send("a@x.dev", "s", "<p>h</p>", "t", sender="treg <dev@updates.treg.to>", reply_to="dev@treg.to")
    assert "reply_to" not in bodies[0] and bodies[0]["from"] == get_settings().email_from
    assert bodies[1]["reply_to"] == "dev@treg.to" and bodies[1]["from"] == "treg <dev@updates.treg.to>"


STORED_REASONS = ("authentication_required", "stripe_unconfirmed", "no_card", "payment_refunded", "max_attempts",
                  "max_attempts:card_declined", "max_attempts:expired_card", "max_attempts:invoice_void",
                  "max_attempts:status_requires_action", "a_future_code")


@pytest.mark.parametrize("reason", STORED_REASONS)
async def test_no_email_shows_a_raw_reason_code(reason, monkeypatch):
    from datetime import datetime
    from treg.models import Org

    org = Org(id=1, name="Acme", slug="acme", autotopup_enabled=False, autotopup_disabled_reason=reason)
    limit, detail = watch.blocking_limit(org, now=datetime(2026, 1, 1), month_spend_micro=0)
    assert limit == watch.LIMIT_OFF and reason in detail  # the operator line keeps the code
    out: list[str] = []

    async def capture(to, subject, html, text, **kw):
        out.extend((subject, html, text))
        return True

    monkeypatch.setattr(email, "_send", capture)
    assert await email.send_autotopup_blocked("o@acme.dev", "Acme", limit, detail, sender="t <d@treg.to>",
                                              disabled_reason=reason)
    for code in [reason, *reason.split(":")]:
        assert all(code not in part for part in out), (code, out[2])
    assert "switched off" in out[2] or "paused" in out[2]


async def test_the_reason_reaches_the_email(sent):
    await notice.email_owners([_blocked(limit=watch.LIMIT_OFF, disabled_reason="max_attempts:card_declined")])
    assert sent[0]["disabled_reason"] == "max_attempts:card_declined"
