"""Stripe top-ups — the paid door into the ledger, so these tests guard the ways it could take or
lose someone's money.

Covered: who may reach the endpoints; the micro-USD ↔ cents conversion at the Stripe boundary and the
amount gate in front of it; webhook signature rejection; a redelivered webhook crediting exactly once
(Stripe delivers at least once and `stripe events resend` exists); and every auto-top-up guard —
consent, cooldown, monthly cap, consecutive failures, and the `authentication_required` decline that
cannot be retried off-session and must disable itself instead.

No network: `billing._sdk` is the single funnel every Stripe SDK call goes through, so patching it
intercepts all of them. The webhook tests sign their payloads with the real HMAC scheme against a
test secret, so the signature check is exercised for real rather than stubbed out.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import hmac
import json
import time
from collections import Counter
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

import pytest
import stripe
from httpx import ASGITransport, AsyncClient
from sqlalchemy import event as sa_event, update
from stripe.params.checkout._session_create_params import (
    SessionCreateParams,
    SessionCreateParamsSetupIntentData,
)
from sqlmodel import select

from conftest import make_upstream, verified_signup, accept_with_code

from treg import adsconv
from treg.application import billing, callers
from treg.domain import money as ledger
from treg.api import app
from treg.config import get_settings
from treg.infra import db as db_module
from treg.infra.db import reset_db, session_maker
from treg.models import AdConversion, EnterpriseSSO, Org

WHSEC = "whsec_test_secret_for_the_suite"


def _h(token: str) -> dict:
    return {"X-Treg-Token": token}


@pytest.fixture
async def c(monkeypatch):
    await reset_db()
    # A key makes billing "configured"; nothing ever reaches Stripe because _sdk is patched per-test.
    s = get_settings()
    monkeypatch.setattr(s, "stripe_secret_key", "sk_test_suite", raising=False)
    monkeypatch.setattr(s, "stripe_webhook_secret", WHSEC, raising=False)
    billing._locks.clear()
    billing._scheduled.clear()
    app.state.http = AsyncClient(transport=ASGITransport(app=make_upstream()), base_url="http://upstream")
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://registry") as client:
        yield client
    await app.state.http.aclose()


async def _org(c: AsyncClient, email: str = "billing@superdesign.dev") -> tuple[int, str]:
    r = await verified_signup(c, json={"email": email})
    assert r.status_code == 200, r.text
    return r.json()["org_id"], r.json()["token"]


async def _member(c: AsyncClient, org_id: int, admin_token: str, email: str, role: str = "member") -> str:
    """Add a second person to the org and return THEIR token (via the invite → accept path)."""
    r = await c.post(f"/orgs/{org_id}/invites", json={"email": email, "role": role}, headers=_h(admin_token))
    assert r.status_code == 200, r.text
    code = r.json()["code"]
    r = await accept_with_code(c, json={"code": code, "email": email})
    assert r.status_code == 200, r.text
    return r.json()["token"]


def _sign(payload: bytes, secret: str = WHSEC, *, t: int | None = None) -> str:
    t = int(time.time()) if t is None else t
    mac = hmac.new(secret.encode(), f"{t}.".encode() + payload, hashlib.sha256).hexdigest()
    return f"t={t},v1={mac}"


async def _deliver(c: AsyncClient, event: dict, *, secret: str = WHSEC) -> object:
    payload = json.dumps(event).encode()
    return await c.post("/billing/stripe/webhook", content=payload,
                        headers={"stripe-signature": _sign(payload, secret),
                                 "content-type": "application/json"})


def _pi_event(org_id: int, *, pi: str = "pi_test_1", cents: int = 1000, auto: str = "0",
              kind: str = "payment_intent.succeeded", **extra) -> dict:
    return {"id": f"evt_{pi}", "type": kind, "data": {"object": {
        "id": pi, "object": "payment_intent", "amount": cents, "amount_received": cents,
        "currency": "usd", "status": "succeeded", "payment_method": "pm_card_visa",
        "metadata": {"treg_org_id": str(org_id), "treg_kind": "topup", "treg_auto": auto},
        **extra}}}


async def _set_org(org_id: int, **fields) -> None:
    async with session_maker() as db:
        org = await db.get(Org, org_id)
        for k, v in fields.items():
            setattr(org, k, v)
        db.add(org)
        await db.commit()


# ---- units: the ONE place micro-USD meets cents ------------------------------------------------
def test_micro_and_cents_convert_exactly():
    assert billing.micro_to_cents(10_000_000) == 1_000      # $10 → 1000 cents
    assert billing.cents_to_micro(1_000) == 10_000_000
    assert billing.usd_to_micro(5) == 5_000_000
    # Round-trip every preset: a conversion bug here charges a card a different number than the
    # ledger credits, which is the one failure nobody notices until reconciliation.
    for usd in (5, 10, 25, 50, 137):
        assert billing.cents_to_micro(billing.micro_to_cents(billing.usd_to_micro(usd))) == usd * 1_000_000


def test_sub_cent_amounts_are_refused_not_rounded():
    """A call costs ~600 micro-USD. Stripe cannot charge that, and rounding it away silently would
    make the card and the ledger disagree — so the conversion refuses instead."""
    with pytest.raises(billing.TopupRejected):
        billing.micro_to_cents(600)


@pytest.mark.parametrize("amount", [4.99, -10, 10.5, 99_999, "abc", None])
def test_amount_validation_rejects_what_we_will_not_charge(amount):
    with pytest.raises(billing.TopupRejected):
        billing.validate_topup_usd(amount)


@pytest.mark.parametrize("amount", [10, 37, 2_000])
def test_amount_validation_accepts_the_minimum_and_above(amount):
    assert billing.validate_topup_usd(amount) == amount


# ---- monthly cap validation ---------------------------------------------------------------------
@pytest.mark.parametrize("amount", [-1, float("inf"), float("nan"), "abc", None, 10.5, 1_000_000_001])
def test_monthly_cap_validation_rejects_invalid_values(amount):
    """Monthly cap rejects negative, non-finite, fractional, non-numeric, or above-ceiling values."""
    with pytest.raises(billing.TopupRejected):
        billing.validate_monthly_cap_usd(amount)


@pytest.mark.parametrize("amount,expected", [
    (0, 0),  # 0 resets to default
    (50000, 50000),  # above single top-up limit, valid for monthly cap
    (1_000_000_000, 1_000_000_000),  # the technical bound
])
def test_monthly_cap_validation_accepts_valid_values(amount, expected):
    """Monthly cap accepts 0 (reset) and whole dollars up to the ceiling."""
    assert billing.validate_monthly_cap_usd(amount) == expected


async def test_single_topup_amount_still_capped_at_2000(c: AsyncClient, monkeypatch):
    """The per-top-up amount is still capped at TOPUP_MAX_USD ($2,000)."""
    org_id, owner = await _org(c)
    monkeypatch.setattr(billing, "_sdk", _no_sdk)
    base = {"enabled": True, "consent": True, "threshold_usd": 5, "monthly_cap_usd": 50000, "setup_url": False}
    # amount_usd above $2,000 should still be rejected
    r = await c.post("/billing/autotopup", headers=_h(owner), json={**base, "amount_usd": 2001})
    assert r.status_code == 422, r.text
    assert "maximum single top-up" in r.text


# ---- endpoint auth ------------------------------------------------------------------------------
async def test_billing_endpoints_require_admin_of_this_org(c: AsyncClient, monkeypatch):
    """A card and an invoice archive are the org's money, not a member's business."""
    org_id, owner = await _org(c)
    member = await _member(c, org_id, owner, "grunt@superdesign.dev")
    monkeypatch.setattr(billing, "_sdk", lambda *a, **k: pytest.fail("must not reach Stripe"))
    for method, path, body in (("GET", "/billing", None),
                               ("POST", "/billing/topup", {"amount_usd": 10}),
                               ("POST", "/billing/autotopup", {"enabled": False}),
                               ("GET", "/billing/history", None),
                               ("POST", "/billing/portal", None)):
        r = await c.request(method, path, json=body, headers=_h(member))
        assert r.status_code == 403, f"{path} let a plain member in: {r.status_code}"
        r = await c.request(method, path, json=body)
        assert r.status_code in (401, 403), f"{path} answered an anonymous caller: {r.status_code}"


async def test_billing_get_reports_state_for_an_admin(c: AsyncClient, monkeypatch):
    org_id, owner = await _org(c)
    r = await c.get("/billing", headers=_h(owner))
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["configured"] is True and body["customer"] is False and body["card_on_file"] is False
    assert body["balance_micro"] == get_settings().promo_grant_micro
    assert body["autotopup"]["enabled"] is False and body["autotopup"]["consented_at"] is None
    assert body["topup"]["min_usd"] == 10
    assert body["topup"]["default_usd"] == 10  # no history yet


@pytest.mark.parametrize("method,path,body", [("POST", "/billing/topup", {"amount_usd": 10}),
                                              ("POST", "/billing/portal", None)])
async def test_billing_is_503_when_stripe_is_not_configured(c: AsyncClient, monkeypatch, method, path, body):
    """A self-hoster with no Stripe key gets a clear "this deployment doesn't sell balance", not a 500."""
    org_id, owner = await _org(c)
    await _set_org(org_id, stripe_customer_id="cus_test_1")
    monkeypatch.setattr(get_settings(), "stripe_secret_key", "", raising=False)
    r = await c.request(method, path, json=body, headers=_h(owner))
    assert r.status_code == 503
    assert (await c.get("/billing", headers=_h(owner))).json()["configured"] is False


# ---- manual top-up: Checkout ------------------------------------------------------------------
async def test_topup_creates_a_usd_checkout_and_never_credits(c: AsyncClient, monkeypatch):
    """The endpoint hands back a URL. Balance moves on the webhook — not here, and not on the return
    redirect, which is a URL the payer controls."""
    org_id, owner = await _org(c)
    calls: list[tuple] = []

    async def fake_sdk(fn, /, **kw):
        calls.append((getattr(fn, "__qualname__", str(fn)), kw))
        if "Customer" in str(fn):
            return {"id": "cus_test_1"}
        return {"id": "cs_test_1", "url": "https://checkout.stripe.com/c/pay/cs_test_1"}

    monkeypatch.setattr(billing, "_sdk", fake_sdk)
    before = (await c.get(f"/orgs/{org_id}/balance", headers=_h(owner))).json()["balance_micro"]
    r = await c.post("/billing/topup", json={"amount_usd": 25}, headers=_h(owner))
    assert r.status_code == 200, r.text
    assert r.json()["url"].startswith("https://checkout.stripe.com/")
    assert r.json()["amount_micro"] == 25_000_000
    session_kw = [kw for name, kw in calls if "Session" in name][0]
    # USD explicitly: the Stripe account's own default currency is AUD, and inheriting it would charge
    # a number the ledger then credits as dollars.
    assert session_kw["line_items"][0]["price_data"]["currency"] == "usd"
    assert session_kw["line_items"][0]["price_data"]["unit_amount"] == 2500  # integer cents
    assert session_kw["mode"] == "payment"
    # The card is saved WITH off-session mandate signals, which is what makes auto-top-up legal later.
    assert session_kw["payment_intent_data"]["setup_future_usage"] == "off_session"
    assert session_kw["payment_intent_data"]["metadata"]["treg_org_id"] == str(org_id)
    # Dynamic payment methods: never pin the list, let Stripe pick what converts.
    assert "payment_method_types" not in session_kw
    # An invoice is the document a finance team accepts, and asking for one must not cost the saved
    # card above. The org travels onto the invoice so one found in Stripe resolves to a team.
    assert session_kw["invoice_creation"]["enabled"] is True
    assert session_kw["invoice_creation"]["invoice_data"]["metadata"]["treg_org_id"] == str(org_id)
    assert session_kw["billing_address_collection"] == "required"
    assert session_kw["customer_update"] == {"address": "auto"}
    after = (await c.get(f"/orgs/{org_id}/balance", headers=_h(owner))).json()["balance_micro"]
    assert after == before, "creating a Checkout session must not move the balance"


async def test_topup_rejects_a_below_minimum_amount(c: AsyncClient, monkeypatch):
    org_id, owner = await _org(c)
    monkeypatch.setattr(billing, "_sdk", lambda *a, **k: pytest.fail("must not reach Stripe"))
    r = await c.post("/billing/topup", json={"amount_usd": 1}, headers=_h(owner))
    assert r.status_code == 422 and "minimum" in r.json()["detail"]


async def test_topup_reuses_the_org_stripe_customer(c: AsyncClient, monkeypatch):
    """A second Customer would orphan the saved card and silently break auto-top-up."""
    org_id, owner = await _org(c)
    created = []

    async def fake_sdk(fn, /, **kw):
        if "Customer" in str(fn):
            created.append(kw)
            return {"id": "cus_test_1"}
        return {"id": "cs_1", "url": "https://checkout.stripe.com/c/pay/cs_1"}

    monkeypatch.setattr(billing, "_sdk", fake_sdk)
    await c.post("/billing/topup", json={"amount_usd": 10}, headers=_h(owner))
    await c.post("/billing/topup", json={"amount_usd": 10}, headers=_h(owner))
    assert len(created) == 1
    async with session_maker() as db:
        assert (await db.get(Org, org_id)).stripe_customer_id == "cus_test_1"


@pytest.mark.parametrize("kind", ["invoice.created", "invoice.paid"])
async def test_invoice_events_are_acknowledged_but_never_credit(c: AsyncClient, kind):
    """`invoice_creation` makes Stripe emit invoice.* for every top-up. Crediting on those as well as
    on the PaymentIntent would be a second door onto the same money."""
    org_id, owner = await _org(c)
    before = (await c.get(f"/orgs/{org_id}/balance", headers=_h(owner))).json()["balance_micro"]
    event = {"id": "evt_inv_1", "type": kind, "data": {"object": {
        "id": "in_test_1", "object": "invoice", "amount_paid": 100_000, "currency": "usd",
        "metadata": {"treg_org_id": str(org_id), "treg_kind": "topup"}}}}
    r = await _deliver(c, event)
    assert r.status_code == 200, r.text
    assert r.json().get("handled") is False
    after = (await c.get(f"/orgs/{org_id}/balance", headers=_h(owner))).json()["balance_micro"]
    assert after == before


# ---- the hosted portal --------------------------------------------------------------------------
async def test_portal_returns_a_one_time_url_for_a_paying_org(c: AsyncClient, monkeypatch):
    org_id, owner = await _org(c)
    await _set_org(org_id, stripe_customer_id="cus_test_1")
    calls: list[tuple] = []

    async def fake_sdk(fn, /, **kw):
        calls.append((getattr(fn, "__qualname__", str(fn)), kw))
        return {"id": "bps_1", "url": "https://billing.stripe.com/p/session/bps_1"}

    monkeypatch.setattr(billing, "_sdk", fake_sdk)
    r = await c.post("/billing/portal", headers=_h(owner))
    assert r.status_code == 200, r.text
    assert r.json()["url"].startswith("https://billing.stripe.com/")
    name, kw = calls[0]
    assert "billing_portal" in name.lower() or "Session" in name
    assert kw["customer"] == "cus_test_1"
    assert kw["return_url"].endswith("/app#billing")
    assert (await c.get("/billing", headers=_h(owner))).json()["portal"] is True


async def test_portal_refuses_an_org_with_no_stripe_customer(c: AsyncClient, monkeypatch):
    """Minting a Customer just to open an empty portal would fill the Stripe account with teams that
    never bought anything — and the portal would have nothing to show them."""
    org_id, owner = await _org(c)
    monkeypatch.setattr(billing, "_sdk", lambda *a, **k: pytest.fail("must not reach Stripe"))
    r = await c.post("/billing/portal", headers=_h(owner))
    assert r.status_code == 422
    assert (await c.get("/billing", headers=_h(owner))).json()["portal"] is False


# ---- payment history ----------------------------------------------------------------------------
def _charge(pi: str, *, invoice: str | None = None, receipt: str = "https://pay.stripe.com/r/1") -> dict:
    return {"id": f"ch_{pi}", "payment_intent": pi, "receipt_url": receipt, "invoice": invoice}


def _invoice(iid: str, *, number: str = "TREG-0001") -> dict:
    return {"id": iid, "number": number,
            "invoice_pdf": f"https://pay.stripe.com/invoice/{iid}/pdf",
            "hosted_invoice_url": f"https://invoice.stripe.com/i/{iid}"}


def _docs_sdk(charges: list[dict], invoices: list[dict]):
    async def fake_sdk(fn, /, **kw):
        return {"data": invoices if "Invoice" in str(fn) else charges}
    return fake_sdk


async def test_history_links_each_purchase_to_its_invoice(c: AsyncClient, monkeypatch):
    """Rows come from our own credit blocks so the history can never contradict the balance; Stripe is
    asked only for the documents. A payment with no invoice still gets its receipt."""
    org_id, owner = await _org(c)
    await _set_org(org_id, stripe_customer_id="cus_test_1")
    async with session_maker() as db:
        await ledger.topup(db, org_id, 10_000_000, "pi_manual", meta={"source": "stripe"})
        await ledger.topup(db, org_id, 25_000_000, "pi_auto", meta={"auto": True, "source": "stripe"})
        await db.commit()

    monkeypatch.setattr(billing, "_sdk", _docs_sdk(
        [_charge("pi_manual", invoice="in_1"), _charge("pi_auto")], [_invoice("in_1")]))
    r = await c.get("/billing/history", headers=_h(owner))
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["stripe_ok"] is True
    rows = {i["payment_intent"]: i for i in body["items"]}
    assert rows["pi_manual"]["amount_micro"] == 10_000_000
    assert rows["pi_manual"]["invoice_pdf"].endswith("/pdf")
    assert rows["pi_manual"]["invoice_number"] == "TREG-0001"
    assert rows["pi_manual"]["auto"] is False
    # A historical auto charge has no invoice; future invoice-made charges do.
    assert rows["pi_auto"]["invoice_pdf"] == ""
    assert rows["pi_auto"]["receipt_url"].startswith("https://pay.stripe.com/")
    assert rows["pi_auto"]["auto"] is True
    # Newest first.
    assert [i["payment_intent"] for i in body["items"]] == ["pi_auto", "pi_manual"]


async def test_history_links_invoice_payment_to_auto_topup(c: AsyncClient, monkeypatch):
    org_id, owner = await _org(c)
    await _set_org(org_id, stripe_customer_id="cus_test_1")
    async with session_maker() as db:
        await ledger.topup(db, org_id, 10_000_000, "pi_invoiced_auto", meta={"auto": True})
        await db.commit()
    invoice = _invoice("in_auto")
    invoice["payments"] = {"data": [{"payment": {"payment_intent": "pi_invoiced_auto"}}]}
    monkeypatch.setattr(billing, "_sdk", _docs_sdk([_charge("pi_invoiced_auto")], [invoice]))
    body = (await c.get("/billing/history", headers=_h(owner))).json()
    assert body["items"][0]["invoice_number"] == "TREG-0001"
    assert body["items"][0]["invoice_pdf"].endswith("/pdf")


async def test_history_excludes_the_signup_promo(c: AsyncClient, monkeypatch):
    """The free grant is balance, not a payment — listing it would offer an invoice for money nobody
    paid."""
    org_id, owner = await _org(c)
    await _set_org(org_id, stripe_customer_id="cus_test_1")
    monkeypatch.setattr(billing, "_sdk", _docs_sdk([], []))
    assert (await c.get("/billing/history", headers=_h(owner))).json()["items"] == []


async def test_history_names_a_credit_only_when_it_has_a_note_for_the_team(c: AsyncClient, monkeypatch):
    org_id, owner = await _org(c)
    monkeypatch.setattr(get_settings(), "admin_token", "ENV-ADMIN-SECRET")
    admin = {"X-Treg-Token": "ENV-ADMIN-SECRET"}
    for body in ({"amount_usd": "5", "ref": "ops-1", "reason": "internal words"},
                 {"amount_usd": "0.22", "ref": "ops-2", "reason": "internal words",
                  "customer_note": "Lookups that found nothing were charged by mistake."}):
        assert (await c.post(f"/admin/orgs/{org_id}/credit", headers=admin, json=body)).status_code == 200
    page = await c.get("/billing/history", headers=_h(owner))
    [credit] = page.json()["credits"]
    assert (credit["amount_micro"], credit["note"]) == (220_000, "Lookups that found nothing were charged by mistake.")
    assert page.json()["items"] == [] and "internal words" not in page.text


async def test_history_survives_a_stripe_outage(c: AsyncClient, monkeypatch):
    """A Stripe hiccup should cost the payer their download button, not their payment history."""
    org_id, owner = await _org(c)
    await _set_org(org_id, stripe_customer_id="cus_test_1")
    async with session_maker() as db:
        await ledger.topup(db, org_id, 10_000_000, "pi_manual", meta={"source": "stripe"})
        await db.commit()

    async def boom(fn, /, **kw):
        raise stripe.APIConnectionError("stripe is down")

    monkeypatch.setattr(billing, "_sdk", boom)
    r = await c.get("/billing/history", headers=_h(owner))
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["stripe_ok"] is False
    assert body["items"][0]["amount_micro"] == 10_000_000  # the amount is still right
    assert body["items"][0]["invoice_pdf"] == "" and body["items"][0]["receipt_url"] == ""


async def test_history_of_a_team_that_never_paid_is_empty_not_an_error(c: AsyncClient, monkeypatch):
    org_id, owner = await _org(c)
    monkeypatch.setattr(billing, "_sdk", lambda *a, **k: pytest.fail("no customer — must not ask Stripe"))
    r = await c.get("/billing/history", headers=_h(owner))
    assert r.status_code == 200 and r.json()["items"] == []


async def test_history_merges_and_pages_topups_with_sso_invoices(c: AsyncClient, monkeypatch):
    org_id, owner = await _org(c)
    await _set_org(org_id, stripe_customer_id="cus_one_team")
    async with session_maker() as db:
        db.add(EnterpriseSSO(org_id=org_id, plan="sso_directory", subscription_status="active",
                             stripe_subscription_id="sub_one_team"))
        await ledger.topup(db, org_id, 20_000_000, "pi_manual", meta={"source": "stripe"})
        await db.commit()
    seen = []

    async def fake_sdk(fn, /, **kw):
        seen.append((fn, kw))
        if fn == billing.stripe_adapter.CHARGE_LIST:
            if kw.get("payment_intent") == "pi_sso":
                return {"data": [{"status": "succeeded", "receipt_url": "https://pay.stripe.test/sso-receipt"}]}
            return {"data": [_charge("pi_manual")]}
        if fn == billing.stripe_adapter.INVOICE_LIST:
            assert kw["customer"] == "cus_one_team"
            return {"data": [{**_invoice("in_sso"), "created": int(time.time()) + 3600,
                              "total": 29900, "currency": "usd", "status": "paid",
                              "parent": {"subscription_details": {"subscription": "sub_one_team"}},
                              "payments": {"data": [{"payment": {"payment_intent": "pi_sso"}}]}}],
                    "has_more": False} if not kw.get("starting_after") else {"data": [], "has_more": False}
        pytest.fail(f"unexpected Stripe call: {fn}")

    monkeypatch.setattr(billing, "_sdk", fake_sdk)
    first = (await c.get("/billing/history?limit=1", headers=_h(owner))).json()
    assert len(first["items"]) == 1
    assert first["items"][0]["kind"] == "subscription"
    assert first["items"][0]["amount_micro"] == 299_000_000
    assert first["items"][0]["invoice_pdf"].endswith("/pdf")
    assert first["items"][0]["receipt_url"] == "https://pay.stripe.test/sso-receipt"
    assert first["next_cursor"]
    second = (await c.get("/billing/history", params={"limit": 1, "cursor": first["next_cursor"]},
                          headers=_h(owner))).json()
    assert [i["kind"] for i in second["items"]] == ["manual"]
    assert second["items"][0]["amount_micro"] == 20_000_000
    assert second["next_cursor"] is None
    assert any(kw.get("starting_after") == "in_sso" for _, kw in seen)


async def test_history_keeps_invoices_from_an_earlier_sso_purchase(c: AsyncClient, monkeypatch):
    org_id, owner = await _org(c)
    await _set_org(org_id, stripe_customer_id="cus_one_team")
    async with session_maker() as db:
        db.add(EnterpriseSSO(org_id=org_id, stripe_subscription_id="sub_current"))
        await db.commit()

    async def fake_sdk(fn, /, **kw):
        assert fn == billing.stripe_adapter.INVOICE_LIST
        assert kw["customer"] == "cus_one_team"
        return {"data": [
            {**_invoice("in_topup"), "total": 2000, "created": 3,
             "metadata": {"treg_kind": "topup"}},
            {**_invoice("in_old_sso"), "total": 29900, "created": 2,
             "parent": {"subscription_details": {"subscription": "sub_old",
                         "metadata": {"treg_kind": "enterprise_sso", "treg_org_id": str(org_id)}}}},
        ], "has_more": False}

    monkeypatch.setattr(billing, "_sdk", fake_sdk)
    body = (await c.get("/billing/history?kind=subscription", headers=_h(owner))).json()
    assert [i["id"] for i in body["items"]] == ["in_old_sso"]


async def test_history_filters_and_rejects_bad_cursor(c: AsyncClient, monkeypatch):
    org_id, owner = await _org(c)
    await _set_org(org_id, stripe_customer_id="cus_one_team")
    async with session_maker() as db:
        await ledger.topup(db, org_id, 10_000_000, "pi_manual", meta={"source": "stripe"})
        await ledger.topup(db, org_id, 20_000_000, "pi_auto", meta={"source": "stripe", "auto": True})
        await db.commit()
    monkeypatch.setattr(billing, "_sdk", _docs_sdk([], []))
    for kind, expected in [("manual", "pi_manual"), ("auto", "pi_auto")]:
        body = (await c.get("/billing/history", params={"kind": kind}, headers=_h(owner))).json()
        assert [i["payment_intent"] for i in body["items"]] == [expected]
    first = (await c.get("/billing/history?limit=1&kind=all", headers=_h(owner))).json()
    second = (await c.get("/billing/history", params={"limit": 1, "kind": "all",
                                                       "cursor": first["next_cursor"]}, headers=_h(owner))).json()
    assert {first["items"][0]["payment_intent"], second["items"][0]["payment_intent"]} == {"pi_auto", "pi_manual"}
    assert second["next_cursor"] is None
    assert (await c.get("/billing/history?cursor=invalid", headers=_h(owner))).status_code == 422


async def test_history_stripe_outage_keeps_topups_but_marks_invoices_unavailable(c: AsyncClient, monkeypatch):
    org_id, owner = await _org(c)
    await _set_org(org_id, stripe_customer_id="cus_one_team")
    async with session_maker() as db:
        db.add(EnterpriseSSO(org_id=org_id, stripe_subscription_id="sub_one_team"))
        await ledger.topup(db, org_id, 10_000_000, "pi_manual", meta={"source": "stripe"})
        await db.commit()

    async def unavailable(fn, /, **kw):
        raise stripe.APIConnectionError("Stripe unavailable")

    monkeypatch.setattr(billing, "_sdk", unavailable)
    body = (await c.get("/billing/history", headers=_h(owner))).json()
    assert [i["kind"] for i in body["items"]] == ["manual"]
    assert body["subscription_invoices_ok"] is False
    assert body["next_cursor"] is None


# ---- webhook: signature ------------------------------------------------------------------------
async def test_webhook_rejects_a_bad_signature(c: AsyncClient):
    org_id, _ = await _org(c)
    payload = json.dumps(_pi_event(org_id)).encode()
    for header in ("", "t=1,v1=deadbeef", _sign(payload, "whsec_the_wrong_secret")):
        r = await c.post("/billing/stripe/webhook", content=payload,
                         headers={"stripe-signature": header})
        assert r.status_code == 400, f"a payload signed with {header!r} was accepted"
    async with session_maker() as db:
        assert await ledger.balance_of(db, org_id) == get_settings().promo_grant_micro


async def test_webhook_rejects_a_stale_timestamp(c: AsyncClient):
    """A captured-and-replayed delivery: correctly signed, hours old. The SDK's tolerance window
    refuses it, which is the whole point of signing `{t}.{body}` rather than the body alone."""
    org_id, _ = await _org(c)
    payload = json.dumps(_pi_event(org_id)).encode()
    old = int(time.time()) - 7200
    r = await c.post("/billing/stripe/webhook", content=payload,
                     headers={"stripe-signature": _sign(payload, t=old)})
    assert r.status_code == 400


async def test_webhook_404s_when_no_secret_is_configured(c: AsyncClient, monkeypatch):
    """Same posture as the demo feed's webhook: an unconfigured deploy exposes no unauthenticated POST."""
    org_id, _ = await _org(c)
    monkeypatch.setattr(get_settings(), "stripe_webhook_secret", "", raising=False)
    payload = json.dumps(_pi_event(org_id)).encode()
    r = await c.post("/billing/stripe/webhook", content=payload,
                     headers={"stripe-signature": _sign(payload)})
    assert r.status_code == 404


# ---- webhook: crediting + idempotency ----------------------------------------------------------
async def test_payment_intent_succeeded_credits_the_balance_once(c: AsyncClient, monkeypatch):
    """The redelivery case. Stripe delivers at least once, retries for days, and `stripe events
    resend` exists — so the same event twice must credit once."""
    org_id, owner = await _org(c)
    monkeypatch.setattr(billing, "_sdk", _no_sdk)
    promo = get_settings().promo_grant_micro
    event = _pi_event(org_id, pi="pi_credit_once", cents=1000)

    first = await _deliver(c, event)
    assert first.status_code == 200, first.text
    assert first.json()["credited"] is True
    second = await _deliver(c, event)
    assert second.status_code == 200 and second.json()["credited"] is False

    body = (await c.get(f"/orgs/{org_id}/balance", headers=_h(owner))).json()
    assert body["balance_micro"] == promo + 10_000_000  # 1000 cents == $10 == 10_000_000 micro
    topups = [e for e in body["entries"]["items"] if e["kind"] == "topup"]
    assert len(topups) == 1, "a redelivered webhook wrote a second ledger entry"
    assert [b["kind"] for b in body["blocks"]].count("purchased") == 1


async def test_checkout_completed_and_payment_intent_are_the_same_credit(c: AsyncClient, monkeypatch):
    """Both events fire for one purchase, in an order Stripe does not promise. Keying idempotency on
    the PaymentIntent id is what makes either one safe to arrive first."""
    org_id, owner = await _org(c)
    monkeypatch.setattr(billing, "_sdk", _no_sdk)
    pi = "pi_one_purchase"
    session_event = {"id": "evt_cs", "type": "checkout.session.completed", "data": {"object": {
        "id": "cs_1", "object": "checkout.session", "mode": "payment", "payment_status": "paid",
        "amount_total": 2500, "currency": "usd", "payment_intent": pi,
        "metadata": {"treg_org_id": str(org_id), "treg_kind": "topup"}}}}
    assert (await _deliver(c, session_event)).json()["credited"] is True
    assert (await _deliver(c, _pi_event(org_id, pi=pi, cents=2500))).json()["credited"] is False
    body = (await c.get(f"/orgs/{org_id}/balance", headers=_h(owner))).json()
    assert body["balance_micro"] == get_settings().promo_grant_micro + 25_000_000
    assert len([e for e in body["entries"]["items"] if e["kind"] == "topup"]) == 1


async def test_credit_uses_the_amount_stripe_charged_not_the_metadata(c: AsyncClient, monkeypatch):
    """Only the collected amount may become balance. Metadata is a hint; the charge is the fact."""
    org_id, owner = await _org(c)
    monkeypatch.setattr(billing, "_sdk", _no_sdk)
    event = _pi_event(org_id, pi="pi_partial", cents=1000)
    event["data"]["object"]["amount_received"] = 700  # the card only cleared $7
    await _deliver(c, event)
    body = (await c.get(f"/orgs/{org_id}/balance", headers=_h(owner))).json()
    assert body["balance_micro"] == get_settings().promo_grant_micro + 7_000_000


async def test_an_unrelated_payment_is_ignored(c: AsyncClient, monkeypatch):
    """The account also takes the landing-page demo's charges. `treg_kind` is what keeps them out of
    someone's balance."""
    org_id, owner = await _org(c)
    monkeypatch.setattr(billing, "_sdk", _no_sdk)
    event = _pi_event(org_id, pi="pi_demo")
    event["data"]["object"]["metadata"] = {"visitor": "swift-otter-12"}
    r = await _deliver(c, event)
    assert r.status_code == 200 and r.json()["handled"] is False
    body = (await c.get(f"/orgs/{org_id}/balance", headers=_h(owner))).json()
    assert body["balance_micro"] == get_settings().promo_grant_micro


async def test_setup_intent_succeeded_saves_the_card_and_arms_a_consented_org(c: AsyncClient, monkeypatch):
    org_id, owner = await _org(c)
    monkeypatch.setattr(billing, "_sdk", _card_sync_only)
    await _set_org(org_id, autotopup_consented_at=datetime.now(timezone.utc).replace(tzinfo=None),
                   autotopup_disabled_reason="no_card", stripe_customer_id="cus_1")
    event = {"id": "evt_si", "type": "setup_intent.succeeded", "data": {"object": {
        "id": "seti_1", "object": "setup_intent", "payment_method": "pm_saved_1",
        "metadata": {"treg_org_id": str(org_id), "treg_kind": "autotopup_card"}}}}
    r = await _deliver(c, event)
    assert r.status_code == 200 and r.json()["payment_method_saved"] is True
    state = (await c.get("/billing", headers=_h(owner))).json()
    assert state["card_on_file"] is True
    # Consent was already recorded and the only thing missing was a card — so it arms itself.
    assert state["autotopup"]["enabled"] is True and state["autotopup"]["disabled_reason"] is None


# ---- auto top-up: preferences + consent --------------------------------------------------------
async def test_enabling_autotopup_without_consent_is_refused(c: AsyncClient, monkeypatch):
    """An off-session charge with no recorded mandate is an unauthorized charge under PSD2/SCA."""
    org_id, owner = await _org(c)
    monkeypatch.setattr(billing, "_sdk", _no_sdk)
    r = await c.post("/billing/autotopup", json={"enabled": True}, headers=_h(owner))
    assert r.status_code == 422 and "consent" in r.json()["detail"]
    async with session_maker() as db:
        org = await db.get(Org, org_id)
    assert org.autotopup_enabled is False and org.autotopup_consented_at is None


async def test_enabling_autotopup_stores_consent_and_returns_a_card_flow(c: AsyncClient, monkeypatch):
    """No card yet: consent + numbers are stored, and Stripe's hosted page collects the card. That
    ORDER is the point — the human agreed to these numbers before any card existed."""
    org_id, owner = await _org(c)

    async def fake_sdk(fn, /, **kw):
        if "Customer" in str(fn):
            return {"id": "cus_test_1"}
        assert kw.get("mode") == "setup", kw
        return {"id": "cs_setup", "url": "https://checkout.stripe.com/c/pay/cs_setup"}

    monkeypatch.setattr(billing, "_sdk", fake_sdk)
    r = await c.post("/billing/autotopup",
                     json={"enabled": True, "consent": True, "threshold_usd": 5, "amount_usd": 25},
                     headers=_h(owner))
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["setup_url"].startswith("https://checkout.stripe.com/")
    assert body["autotopup"]["consented_at"] is not None
    assert body["autotopup"]["amount_micro"] == 25_000_000
    assert body["autotopup"]["threshold_micro"] == 5_000_000
    # Not armed until there is something to charge — an enabled policy with no card would just fail.
    assert body["autotopup"]["enabled"] is False
    assert body["autotopup"]["disabled_reason"] == "no_card"


async def test_disabling_autotopup_clears_the_failure_banner(c: AsyncClient, monkeypatch):
    org_id, owner = await _org(c)
    monkeypatch.setattr(billing, "_sdk", _no_sdk)
    await _set_org(org_id, autotopup_enabled=True, autotopup_disabled_reason="card_declined",
                   autotopup_consented_at=billing._now())
    r = await c.post("/billing/autotopup", json={"enabled": False}, headers=_h(owner))
    assert r.status_code == 200
    assert r.json()["autotopup"]["enabled"] is False
    assert r.json()["autotopup"]["disabled_reason"] is None


@pytest.mark.parametrize("reason,message", [
    ("max_attempts:card_declined", "Your card was declined, so auto top-up was switched off. "
                                   "Update your card and switch auto top-up back on."),
    ("max_attempts:expired_card", "Your card charge failed several times, so auto top-up was switched off. "
                                  "Update your card and switch auto top-up back on."),
    ("no_card", None), (None, None)])
async def test_billing_says_in_words_that_declines_switched_auto_topup_off(
        c: AsyncClient, monkeypatch, reason, message):
    org_id, owner = await _org(c)
    monkeypatch.setattr(billing, "_sdk", _no_sdk)
    await _set_org(org_id, autotopup_disabled_reason=reason)
    auto = (await c.get("/billing", headers=_h(owner))).json()["autotopup"]
    assert auto["disabled_message"] == message and auto["disabled_reason"] == reason


async def test_setup_checkout_sends_valid_stripe_params(c: AsyncClient, monkeypatch):
    """The fake cannot reject what Stripe rejects, so the call is checked against the SDK's own
    parameter types: an unknown key (`setup_intent_data.usage`) and a missing `currency` in setup
    mode each made every card-less enable fail with 422."""
    org_id, owner = await _org(c)
    captured: list[dict] = []

    async def capture_sdk(fn, /, **kw):
        if "Customer" in str(fn):
            return {"id": "cus_test_params"}
        if "Session" in str(fn):
            captured.append(kw)
            return {"id": "cs_params", "url": "https://checkout.stripe.com/c/pay/cs_params"}
        raise AssertionError(f"unexpected call: {fn}")

    monkeypatch.setattr(billing, "_sdk", capture_sdk)
    r = await c.post("/billing/autotopup",
                     json={"enabled": True, "consent": True, "threshold_usd": 5, "amount_usd": 25},
                     headers=_h(owner))
    assert r.status_code == 200, r.text
    assert len(captured) == 1, "expected one Checkout session create call"
    session_kw = captured[0]
    assert session_kw["mode"] == "setup"
    assert set(session_kw) <= set(SessionCreateParams.__annotations__)
    # Required in setup mode without `payment_method_types`; the account default is not USD.
    assert session_kw["currency"] == "usd"
    setup_data = session_kw.get("setup_intent_data", {})
    assert set(setup_data) <= set(SessionCreateParamsSetupIntentData.__annotations__)
    assert setup_data.get("metadata", {}).get("treg_org_id") == str(org_id)
    assert session_kw.get("metadata", {}).get("treg_org_id") == str(org_id)


async def test_setup_checkout_stripe_error_returns_422_not_500(c: AsyncClient, monkeypatch):
    """A Stripe InvalidRequestError must surface as a clean 422 with a JSON detail, not a 500 trace."""
    org_id, owner = await _org(c)

    async def reject_sdk(fn, /, **kw):
        if "Customer" in str(fn):
            return {"id": "cus_test_reject"}
        if "Session" in str(fn):
            raise billing.stripe_adapter.InvalidRequestError(
                "Received unknown parameter: setup_intent_data[usage]",
                param="setup_intent_data[usage]")
        raise AssertionError(f"unexpected call: {fn}")

    monkeypatch.setattr(billing, "_sdk", reject_sdk)
    r = await c.post("/billing/autotopup",
                     json={"enabled": True, "consent": True, "threshold_usd": 5, "amount_usd": 25},
                     headers=_h(owner))
    assert r.status_code == 422, f"expected 422, got {r.status_code}: {r.text}"
    assert "detail" in r.json(), "error response must include detail"


# ---- auto top-up: the charge and its guards ----------------------------------------------------
async def _armed(org_id: int, **over) -> None:
    """Put an org in the state where an auto-charge is legitimate: consent, customer, card, enabled."""
    fields = dict(autotopup_enabled=True, autotopup_consented_at=billing._now(),
                  stripe_customer_id="cus_armed", stripe_default_pm="pm_armed",
                  autotopup_threshold_micro=5_000_000, autotopup_amount_micro=10_000_000,
                  autotopup_monthly_cap_micro=100_000_000, balance_micro=100)
    fields.update(over)
    await _set_org(org_id, **fields)


async def _attempt(org_id: int) -> dict:
    async with session_maker() as db:
        return await billing.attempt_auto_topup(db, org_id)


def _invoice_sdk(pi_id: str = "pi_auto_1", cents: int = 1000, *, pay_error=None,
                 pi_status: str = "succeeded", payment_method: str = "pm_armed"):
    """A small Stripe invoice adapter with idempotent writes and a real payment association."""
    state = {"status": "draft", "invoice_count": 0, "item_count": 0, "charge_count": 0,
             "invoice": None, "item": None, "prior_invoices": [], "prepay_pi": False,
             "customer_default": None, "pm_customer": "cus_armed"}  # Stripe's view
    responses = {}

    async def fake_sdk(fn, /, **kw):
        fake_sdk.calls.append((fn, kw))
        key = kw.get("idempotency_key")
        if key and key in responses:
            return responses[key]
        if fn == billing.stripe_adapter.PAYMENT_METHOD_RETRIEVE:
            result = {"id": kw["id"], "customer": state["pm_customer"]}
        elif fn == billing.stripe_adapter.CUSTOMER_MODIFY:
            state["customer_default"] = kw["invoice_settings"]["default_payment_method"]
            result = {"id": kw["id"], "invoice_settings": kw["invoice_settings"]}
        elif fn == billing.stripe_adapter.INVOICE_LIST:
            result = {"data": ([state["invoice"]] if state["invoice"] else [])
                      + state["prior_invoices"], "has_more": False}
        elif fn == billing.stripe_adapter.INVOICE_CREATE:
            assert kw["currency"] == "usd" and kw["auto_advance"] is False
            assert kw["pending_invoice_items_behavior"] == "exclude"
            assert kw["discounts"] == ""
            assert kw["metadata"]["treg_kind"] == "topup"
            assert kw["default_payment_method"] == payment_method
            state["invoice_count"] += 1
            result = {"id": "in_auto_1", "status": "draft", "metadata": kw["metadata"],
                      "default_payment_method": payment_method}
            state["invoice"] = result
        elif fn == billing.stripe_adapter.INVOICE_ITEM_LIST:
            result = {"data": [state["item"]] if state["item"] else [], "has_more": False}
        elif fn == billing.stripe_adapter.INVOICE_ITEM_CREATE:
            assert kw["invoice"] == "in_auto_1" and kw["amount"] == cents
            assert kw["currency"] == "usd"
            assert kw["discountable"] is False
            state["item_count"] += 1
            result = {"id": "ii_auto_1", "metadata": kw["metadata"]}
            state["item"] = result
        elif fn == billing.stripe_adapter.INVOICE_FINALIZE:
            assert kw["invoice"] == "in_auto_1"
            assert kw["auto_advance"] is False
            state["status"] = "open"
            result = {"id": "in_auto_1", "status": "open"}
            state["invoice"] = {**state["invoice"], **result}
        elif fn == billing.stripe_adapter.INVOICE_PAY:
            assert kw["invoice"] == "in_auto_1"
            assert kw["off_session"] is True and kw["payment_method"] == payment_method
            if pay_error:
                state["pay_attempted"] = True
                raise pay_error
            state["charge_count"] += 1
            state["status"] = "paid" if pi_status == "succeeded" else "open"
            result = {"id": "in_auto_1", "status": state["status"],
                      "amount_paid": cents if pi_status == "succeeded" else 0,
                      "payments": {"data": [{"payment": {"payment_intent": pi_id}}]}}
            state["invoice"] = {**state["invoice"], **result}
        elif fn == billing.stripe_adapter.PAYMENT_INTENT_RETRIEVE:
            status = ("requires_confirmation" if state["prepay_pi"] and not state["charge_count"]
                      and not state.get("pay_attempted")
                      else pi_status)
            result = {"id": pi_id, "status": status, "currency": "usd",
                      "amount_received": cents if status == "succeeded" else 0}
        elif fn == billing.stripe_adapter.INVOICE_RETRIEVE:
            result = state["invoice"] or {"id": "in_auto_1", "status": state["status"],
                       "metadata": {"treg_kind": "topup", "treg_org_id": state.get("org_id", ""),
                                    "treg_auto": "1"}}
        elif fn == billing.stripe_adapter.INVOICE_VOID:
            assert kw["invoice"] == "in_auto_1"
            state["status"] = "void"
            result = {"id": "in_auto_1", "status": "void"}
            state["invoice"] = {**state["invoice"], **result}
        elif fn == billing.stripe_adapter.INVOICE_PAYMENT_LIST:
            result = {"data": ([{"invoice": "in_auto_1", "payment": {"payment_intent": pi_id}}]
                                if kw.get("payment") or state["charge_count"] or state["prepay_pi"]
                                else [])}
        else:
            pytest.fail(f"unexpected Stripe call: {fn}")
        if key:
            responses[key] = result
        return result

    fake_sdk.calls = []
    fake_sdk.state = state
    return fake_sdk


async def test_auto_topup_charges_off_session_and_credits(c: AsyncClient, monkeypatch):
    org_id, owner = await _org(c)
    await _armed(org_id)
    receipts = []

    async def receipt(*args, **kwargs):
        receipts.append((args, kwargs))

    monkeypatch.setattr(billing.email_mod, "send_topup_receipt", receipt)
    sdk = _invoice_sdk()
    sdk.state["org_id"] = str(org_id)
    monkeypatch.setattr(billing, "_sdk", sdk)
    result = await _attempt(org_id)
    assert result["ok"] is True, result
    assert [fn for fn, _ in sdk.calls[:10]] == [
        billing.stripe_adapter.PAYMENT_METHOD_RETRIEVE, billing.stripe_adapter.INVOICE_LIST, billing.stripe_adapter.INVOICE_CREATE,
        billing.stripe_adapter.INVOICE_ITEM_LIST, billing.stripe_adapter.INVOICE_ITEM_CREATE,
        billing.stripe_adapter.INVOICE_FINALIZE, billing.stripe_adapter.INVOICE_RETRIEVE,
        billing.stripe_adapter.INVOICE_PAYMENT_LIST,
        billing.stripe_adapter.INVOICE_PAY,
        billing.stripe_adapter.PAYMENT_INTENT_RETRIEVE]
    assert sdk.calls[2][1]["metadata"]["treg_auto"] == "1"
    assert sdk.state["invoice_count"] == sdk.state["item_count"] == sdk.state["charge_count"] == 1
    body = (await c.get(f"/orgs/{org_id}/balance", headers=_h(owner))).json()
    assert body["balance_micro"] == 100 + 10_000_000
    entry = [e for e in body["entries"]["items"] if e["kind"] == "topup"][0]
    assert entry["meta"]["auto"] is True
    assert len(receipts) == 1 and receipts[0][1]["auto"] is True


async def test_auto_topup_webhook_redelivery_does_not_double_credit(c: AsyncClient, monkeypatch):
    """The off-session charge credits immediately (the succeeded status came back on OUR request), so
    Stripe's later webhook for the same PaymentIntent must be a no-op."""
    org_id, owner = await _org(c)
    await _armed(org_id)
    sdk = _invoice_sdk("pi_auto_dup")
    sdk.state["org_id"] = str(org_id)
    monkeypatch.setattr(billing, "_sdk", sdk)
    assert (await _attempt(org_id))["ok"] is True
    r = await _deliver(c, _pi_event(org_id, pi="pi_auto_dup", cents=1000, auto="1"))
    assert r.json()["credited"] is False
    body = (await c.get(f"/orgs/{org_id}/balance", headers=_h(owner))).json()
    assert body["balance_micro"] == 100 + 10_000_000
    assert len([e for e in body["entries"]["items"] if e["kind"] == "topup"]) == 1


async def test_invoice_payment_webhook_without_pi_metadata_credits_and_replays_once(c: AsyncClient,
                                                                                     monkeypatch):
    org_id, owner = await _org(c)
    await _armed(org_id)
    sdk = _invoice_sdk("pi_invoice_webhook")
    sdk.state["org_id"] = str(org_id)
    monkeypatch.setattr(billing, "_sdk", sdk)
    event = _pi_event(org_id, pi="pi_invoice_webhook", auto="1", metadata={},
                      customer="cus_armed")
    first = await _deliver(c, event)
    assert first.json()["credited"] is True
    second = await _deliver(c, event)
    assert second.json()["credited"] is False
    body = (await c.get(f"/orgs/{org_id}/balance", headers=_h(owner))).json()
    assert body["balance_micro"] == 100 + 10_000_000
    assert len([e for e in body["entries"]["items"] if e["kind"] == "topup"]) == 1
    assert [fn for fn, _ in sdk.calls].count(billing.stripe_adapter.INVOICE_PAYMENT_LIST) == 2


async def test_invoice_payment_failed_webhook_without_pi_metadata_counts_failure(c: AsyncClient,
                                                                                   monkeypatch):
    org_id, owner = await _org(c)
    await _armed(org_id)
    sdk = _invoice_sdk("pi_invoice_failed")
    sdk.state["org_id"] = str(org_id)
    monkeypatch.setattr(billing, "_sdk", sdk)
    event = _pi_event(org_id, pi="pi_invoice_failed", kind="payment_intent.payment_failed",
                      metadata={}, customer="cus_armed",
                      last_payment_error={"code": "card_declined"})
    response = await _deliver(c, event)
    assert response.json()["reason"] == "card_declined"
    state = (await c.get("/billing", headers=_h(owner))).json()["autotopup"]
    assert state["failures"] == 1


@pytest.mark.parametrize("kind", ["payment_intent.succeeded", "payment_intent.payment_failed"])
async def test_metadata_free_unrelated_payment_skips_stripe_lookup(c: AsyncClient, monkeypatch,
                                                                    kind):
    org_id, _ = await _org(c)
    await _armed(org_id)
    monkeypatch.setattr(billing, "_sdk", _no_sdk)
    for customer in (None, "cus_not_ours"):
        event = _pi_event(org_id, kind=kind, metadata={}, customer=customer)
        response = await _deliver(c, event)
        assert response.status_code == 200
        assert response.json()["handled"] is False


async def test_auto_topup_same_key_replay_creates_one_invoice_and_charge(c: AsyncClient, monkeypatch):
    org_id, owner = await _org(c)
    await _armed(org_id)
    sdk = _invoice_sdk("pi_replayed")
    monkeypatch.setattr(billing, "_sdk", sdk)
    monkeypatch.setattr(billing, "_idempotency_key", lambda *args: "treg_same_crossing")
    receipts = []

    async def receipt(*args, **kwargs):
        receipts.append(args)

    monkeypatch.setattr(billing.email_mod, "send_topup_receipt", receipt)
    assert (await _attempt(org_id))["ok"] is True
    await _set_org(org_id, autotopup_last_attempt_at=None, balance_micro=100)
    assert (await _attempt(org_id))["ok"] is True
    assert sdk.state["invoice_count"] == sdk.state["item_count"] == sdk.state["charge_count"] == 1
    assert len(receipts) == 1
    body = (await c.get(f"/orgs/{org_id}/balance", headers=_h(owner))).json()
    assert len([e for e in body["entries"]["items"] if e["kind"] == "topup"]) == 1


async def test_auto_topup_stripe_error_preserves_unconfirmed_invoice(c: AsyncClient, monkeypatch):
    org_id, owner = await _org(c)
    await _armed(org_id)
    sdk = _invoice_sdk(pay_error=RuntimeError("simulated Stripe outage"))
    monkeypatch.setattr(billing, "_sdk", sdk)
    result = await _attempt(org_id)
    assert result["reason"] == "stripe_unconfirmed"
    assert sdk.state["status"] == "open" and sdk.state["charge_count"] == 0
    assert (await c.get(f"/orgs/{org_id}/balance", headers=_h(owner))).json()["balance_micro"] == 100
    state = (await c.get("/billing", headers=_h(owner))).json()["autotopup"]
    assert state["failures"] == 1 and state["enabled"] is True


@pytest.mark.parametrize("change", ["manual_topup", "card", "amount"])
async def test_older_open_invoice_blocks_new_charge_after_key_changes(c: AsyncClient,
                                                                       monkeypatch, change):
    org_id, owner = await _org(c)
    await _armed(org_id)
    sdk = _invoice_sdk(pi_status="processing")
    monkeypatch.setattr(billing, "_sdk", sdk)
    assert (await _attempt(org_id))["reason"] == "stripe_unconfirmed"
    assert sdk.state["status"] == "open" and sdk.state["charge_count"] == 1
    if change == "manual_topup":
        async with session_maker() as db:
            await ledger.topup(db, org_id, 10_000_000, "pi_manual_after_unknown",
                               meta={"source": "stripe"})
            await db.commit()
    elif change == "card":
        await _set_org(org_id, stripe_default_pm="pm_replacement")
    else:
        await _set_org(org_id, autotopup_amount_micro=20_000_000)
    await _set_org(org_id, balance_micro=100, autotopup_last_attempt_at=None)
    assert (await _attempt(org_id))["reason"] == "stripe_unconfirmed"
    assert sdk.state["invoice_count"] == sdk.state["charge_count"] == 1
    assert sdk.state["status"] == "open"
    body = (await c.get(f"/orgs/{org_id}/balance", headers=_h(owner))).json()
    assert body["balance_micro"] == 100


async def test_older_draft_invoice_blocks_new_charge_after_card_change(c: AsyncClient,
                                                                        monkeypatch):
    org_id, _ = await _org(c)
    await _armed(org_id)
    prior_key = billing._idempotency_key(org_id, 10_000_000, 0, "pm_armed")
    await _set_org(org_id, stripe_default_pm="pm_replacement")
    sdk = _invoice_sdk()
    sdk.state["prior_invoices"] = [{
        "id": "in_prior_draft", "status": "draft",
        "metadata": {"treg_org_id": str(org_id), "treg_kind": "topup", "treg_auto": "1",
                     "treg_attempt_base": prior_key, "treg_attempt_generation": "0"},
    }]
    monkeypatch.setattr(billing, "_sdk", sdk)
    assert (await _attempt(org_id))["reason"] == "stripe_unconfirmed"
    assert sdk.state["invoice_count"] == sdk.state["item_count"] == sdk.state["charge_count"] == 0


async def test_older_paid_but_uncredited_invoice_blocks_new_charge(c: AsyncClient, monkeypatch):
    org_id, _ = await _org(c)
    await _armed(org_id)
    prior_key = billing._idempotency_key(org_id, 10_000_000, 0, "pm_armed")
    async with session_maker() as db:
        await ledger.topup(db, org_id, 10_000_000, "pi_manual_after_lost_reply",
                           meta={"source": "stripe"})
        await db.commit()
    await _set_org(org_id, balance_micro=100)
    sdk = _invoice_sdk()
    sdk.state["prior_invoices"] = [{
        "id": "in_prior_paid", "status": "paid", "created": int(time.time()),
        "metadata": {"treg_org_id": str(org_id), "treg_kind": "topup", "treg_auto": "1",
                     "treg_attempt_base": prior_key, "treg_attempt_generation": "0"},
    }]
    monkeypatch.setattr(billing, "_sdk", sdk)
    assert (await _attempt(org_id))["reason"] == "stripe_unconfirmed"
    assert sdk.state["invoice_count"] == sdk.state["charge_count"] == 0


async def test_recent_paid_invoice_already_credited_allows_next_topup(c: AsyncClient, monkeypatch):
    org_id, _ = await _org(c)
    await _armed(org_id)
    prior_key = billing._idempotency_key(org_id, 10_000_000, 0, "pm_armed")
    async with session_maker() as db:
        await ledger.topup(db, org_id, 10_000_000, "pi_prior_credited", meta={"auto": True})
        await db.commit()
        prior_credit_at = await billing._last_auto_credit_at(db, org_id)
    await _set_org(org_id, balance_micro=100)
    sdk = _invoice_sdk()
    sdk.state["prior_invoices"] = [{
        "id": "in_prior_paid", "status": "paid",
        "created": int(prior_credit_at.replace(tzinfo=timezone.utc).timestamp()),
        "payments": {"data": [{"payment": {"payment_intent": "pi_prior_credited"}}]},
        "metadata": {"treg_org_id": str(org_id), "treg_kind": "topup", "treg_auto": "1",
                     "treg_attempt_base": prior_key, "treg_attempt_generation": "0"},
    }]
    with _connections_held_by_task() as held:
        async with session_maker() as db:
            async def no_db_during_stripe(fn, /, **kw):
                assert held() == 0, f"DB connection held during {fn}"
                return await sdk(fn, **kw)

            monkeypatch.setattr(billing, "_sdk", no_db_during_stripe)
            assert (await billing.attempt_auto_topup(db, org_id))["ok"] is True
    assert sdk.state["invoice_count"] == sdk.state["charge_count"] == 1


async def test_stripe_calls_release_auto_topup_database_connection(c: AsyncClient, monkeypatch):
    org_id, _ = await _org(c)
    await _armed(org_id)
    sdk = _invoice_sdk()
    with _connections_held_by_task() as held:
        async with session_maker() as db:
            async def no_db_during_stripe(fn, /, **kw):
                assert held() == 0, f"DB connection held during {fn}"
                return await sdk(fn, **kw)

            monkeypatch.setattr(billing, "_sdk", no_db_during_stripe)
            assert (await billing.attempt_auto_topup(db, org_id))["ok"] is True


async def test_repeated_unknown_outcomes_pause_without_another_charge(c: AsyncClient,
                                                                       monkeypatch, caplog):
    org_id, owner = await _org(c)
    await _armed(org_id)
    sdk = _invoice_sdk(pay_error=RuntimeError("simulated Stripe outage"))
    monkeypatch.setattr(billing, "_sdk", sdk)
    notices = []

    async def disabled_notice(*args, **kwargs):
        notices.append((args, kwargs))

    monkeypatch.setattr(billing.email_mod, "send_autotopup_disabled", disabled_notice)
    limit = get_settings().autotopup_max_attempts
    for n in range(1, limit + 1):
        await _set_org(org_id, autotopup_last_attempt_at=None)
        result = await _attempt(org_id)
        assert result["reason"] == ("max_attempts" if n == limit else "stripe_unconfirmed")
    state = (await c.get("/billing", headers=_h(owner))).json()["autotopup"]
    assert state["enabled"] is False and state["disabled_reason"] == "stripe_unconfirmed"
    assert sdk.state["invoice_count"] == sdk.state["item_count"] == 1
    assert sdk.state["charge_count"] == 0 and sdk.state["status"] == "open"
    assert len(notices) == 1 and notices[0][0][2] == "stripe_unconfirmed"
    assert sum("outcome unconfirmed" in record.message for record in caplog.records) == limit


async def test_auto_topup_that_loses_the_claim_never_reaches_stripe(c: AsyncClient, monkeypatch):
    """`_lock` is per process. Another web process that read the same old stamp and claimed first
    must leave this attempt with nothing to do, not a second request on the same invoice."""
    org_id, owner = await _org(c)
    await _armed(org_id)
    monkeypatch.setattr(billing, "_sdk", _no_sdk)
    spend = billing.monthly_autotopup_spend

    async def rival_claims_first(db, oid):
        # Runs after this attempt read the stamp and before it claims: the rival's UPDATE lands.
        await db.execute(update(Org).where(Org.id == oid)
                         .values(autotopup_last_attempt_at=billing._now()))
        await db.commit()
        return await spend(db, oid)

    monkeypatch.setattr(billing, "monthly_autotopup_spend", rival_claims_first)
    assert (await _attempt(org_id))["reason"] == "cooldown"
    state = (await c.get("/billing", headers=_h(owner))).json()["autotopup"]
    assert state["failures"] == 0 and state["enabled"] is True


async def test_stripe_conflict_is_not_a_failed_attempt(c: AsyncClient, monkeypatch):
    """A 409 means Stripe is still running another request on this invoice. Counting it as a
    failure switched auto top-up off for teams whose payment then went through."""
    org_id, owner = await _org(c)
    await _armed(org_id)
    conflict = stripe.APIError("concurrent request on this invoice", http_status=409)
    sdk = _invoice_sdk(pay_error=conflict)
    monkeypatch.setattr(billing, "_sdk", sdk)
    notices = []

    async def disabled_notice(*args, **kwargs):
        notices.append(args)

    monkeypatch.setattr(billing.email_mod, "send_autotopup_disabled", disabled_notice)
    for _ in range(get_settings().autotopup_max_attempts + 1):
        await _set_org(org_id, autotopup_last_attempt_at=None)
        assert (await _attempt(org_id))["reason"] == "stripe_busy"
    state = (await c.get("/billing", headers=_h(owner))).json()["autotopup"]
    assert state["failures"] == 0 and state["enabled"] is True and not notices
    assert sdk.state["invoice_count"] == 1 and sdk.state["charge_count"] == 0


async def test_a_paid_attempt_re_arms_a_policy_paused_while_it_ran(c: AsyncClient, monkeypatch):
    """A rival paused the policy as `stripe_unconfirmed` while this attempt was paying the same
    invoice. The payment that resolves the doubt must switch it back on, not leave it off with no
    reason, which reads as a deliberate off."""
    org_id, owner = await _org(c)
    await _armed(org_id)
    monkeypatch.setattr(billing, "_sdk", _invoice_sdk(payment_method="pm_armed"))
    find = billing._attempt_invoice

    async def rival_pauses(*args, **kwargs):
        await _set_org(org_id, autotopup_enabled=False, autotopup_disabled_reason="stripe_unconfirmed",
                       autotopup_failures=3)
        return await find(*args, **kwargs)

    monkeypatch.setattr(billing, "_attempt_invoice", rival_pauses)
    assert (await _attempt(org_id))["ok"] is True
    state = (await c.get("/billing", headers=_h(owner))).json()["autotopup"]
    assert state["enabled"] is True and state["disabled_reason"] is None and state["failures"] == 0


@pytest.mark.parametrize("auto, enabled", [("1", True), ("0", False)])
async def test_a_paid_auto_invoice_re_arms_an_unconfirmed_pause(c: AsyncClient, monkeypatch,
                                                                auto, enabled):
    """`stripe_unconfirmed` asks whether an automatic charge went through. Its payment webhook
    answers that; a manual payment does not, so the pause stays for support to check."""
    org_id, owner = await _org(c)
    monkeypatch.setattr(billing, "_sdk", _card_sync_only)
    await _set_org(org_id, **_declined(autotopup_disabled_reason="stripe_unconfirmed",
                                       stripe_default_pm="pm_card_visa"))
    r = await _deliver(c, _pi_event(org_id, pi="pi_auto_resolved", auto=auto))
    assert r.status_code == 200, r.text
    state = (await c.get("/billing", headers=_h(owner))).json()["autotopup"]
    assert state["enabled"] is enabled
    assert state["disabled_reason"] == (None if enabled else "stripe_unconfirmed")


async def _stored_pm(org_id: int) -> str | None:
    async with session_maker() as db:
        return (await db.get(Org, org_id)).stripe_default_pm


def _customer_updated(customer: str, card: str | None, created: int, *,
                      before: str | None = "pm_armed") -> dict:
    return {"id": f"evt_cu_{created}", "type": "customer.updated", "created": created, "data": {
        "object": {"id": customer, "object": "customer",
                   "invoice_settings": {"default_payment_method": card}},
        "previous_attributes": {"invoice_settings": {"default_payment_method": before}}}}


def _setup_event(org_id: int, card: str, created: int) -> dict:
    return {"id": f"evt_si_{created}", "type": "setup_intent.succeeded", "created": created,
            "data": {"object": {"id": f"seti_{created}", "object": "setup_intent",
                                "payment_method": card, "metadata": {"treg_org_id": str(org_id)}}}}


def _modify_sdk(error: Exception | None = None):
    async def sdk(fn, /, **kw):
        assert fn == billing.stripe_adapter.CUSTOMER_MODIFY, fn
        sdk.calls.append(kw["invoice_settings"]["default_payment_method"])
        sdk.metadata.append(kw.get("metadata"))
        if error is not None:
            raise error
        return {"id": kw["id"]}

    sdk.calls = []
    sdk.metadata = []
    return sdk


async def test_a_portal_card_change_is_the_card_auto_top_up_charges(c: AsyncClient, monkeypatch):
    """The Customer Portal changes the customer's default card and says nothing else. Charging the
    stored card kept billing the card the payer had replaced."""
    org_id, _ = await _org(c)
    await _armed(org_id, stripe_default_pm_at=100)
    sync = _modify_sdk()
    monkeypatch.setattr(billing, "_sdk", sync)
    r = await _deliver(c, _customer_updated("cus_armed", "pm_portal", 200))
    assert r.json()["handled"] is True and r.json()["changed"] is True
    assert sync.metadata == [{"treg_card": "pm_portal", "treg_card_chosen_at": "200"}]
    sdk = _invoice_sdk(payment_method="pm_portal")
    monkeypatch.setattr(billing, "_sdk", sdk)
    assert (await _attempt(org_id))["ok"] is True
    assert [kw["payment_method"] for fn, kw in sdk.calls
            if fn == billing.stripe_adapter.INVOICE_PAY] == ["pm_portal"]


async def test_without_a_portal_change_the_stored_card_is_charged(c: AsyncClient, monkeypatch):
    org_id, _ = await _org(c)
    await _armed(org_id)
    sdk = _invoice_sdk(payment_method="pm_armed")
    monkeypatch.setattr(billing, "_sdk", sdk)
    assert (await _attempt(org_id))["ok"] is True
    assert sdk.state["charge_count"] == 1 and await _stored_pm(org_id) == "pm_armed"


async def test_the_newest_card_choice_wins_whatever_order_events_arrive(c: AsyncClient,
                                                                        monkeypatch):
    org_id, _ = await _org(c)
    await _armed(org_id, stripe_default_pm_at=100)
    sdk = _modify_sdk()
    monkeypatch.setattr(billing, "_sdk", sdk)
    # Portal at 300, then a late treg save from 200: the portal card stays, Stripe is not touched.
    await _deliver(c, _customer_updated("cus_armed", "pm_portal", 300))
    r = await _deliver(c, _setup_event(org_id, "pm_treg_old", 200))
    assert r.json()["changed"] is False and sdk.calls == ["pm_portal"]
    # A late portal event from 250 loses too, and Stripe is set back to the stored choice.
    await _deliver(c, _customer_updated("cus_armed", "pm_older_portal", 250, before="pm_x"))
    assert await _stored_pm(org_id) == "pm_portal" and sdk.calls == ["pm_portal", "pm_portal"]
    # A newer treg save wins and becomes Stripe's default.
    await _deliver(c, _setup_event(org_id, "pm_treg_new", 400))
    assert await _stored_pm(org_id) == "pm_treg_new" and sdk.calls[-1] == "pm_treg_new"
    # On a tie the portal wins.
    await _deliver(c, _customer_updated("cus_armed", "pm_tie_portal", 400, before="pm_treg_new"))
    await _deliver(c, _setup_event(org_id, "pm_tie_treg", 400))
    assert await _stored_pm(org_id) == "pm_tie_portal"


def _own_write(customer: str, card: str, chosen_at: int, created: int) -> dict:
    """The `customer.updated` Stripe sends for treg's own write of the default card."""
    event = _customer_updated(customer, card, created, before="pm_x")
    event["data"]["object"]["metadata"] = {"treg_card": card,
                                           "treg_card_chosen_at": str(chosen_at)}
    event["data"]["previous_attributes"]["metadata"] = {"treg_card": None}
    return event


@pytest.mark.parametrize("own_write_first", [True, False])
async def test_treg_own_stripe_write_keeps_the_time_of_the_choice(c: AsyncClient, monkeypatch,
                                                                  own_write_first):
    """A treg save from 100 arrives late and is written to Stripe at 200, while the payer's portal
    choice from 150 is still on its way. The echo of treg's write must not count as a choice at
    200, or the portal choice loses."""
    org_id, _ = await _org(c)
    await _armed(org_id, stripe_default_pm_at=50)
    monkeypatch.setattr(billing, "_sdk", _modify_sdk())
    await _deliver(c, _setup_event(org_id, "pm_treg", 100))
    echo, portal = (_own_write("cus_armed", "pm_treg", 100, 200),
                    _customer_updated("cus_armed", "pm_portal", 150, before="pm_armed"))
    for event in ((echo, portal) if own_write_first else (portal, echo)):
        assert (await _deliver(c, event)).status_code == 200
    assert await _stored_pm(org_id) == "pm_portal"


async def test_an_older_stripe_write_that_finishes_last_is_repaired(c: AsyncClient, monkeypatch):
    """treg's Stripe writes run after commit and can finish out of order: the write of B (chosen at
    100) lands after the write of C (chosen at 200). Stripe then holds B while treg stores C, and a
    later portal pick of B would be no change Stripe reports."""
    org_id, _ = await _org(c)
    await _armed(org_id, stripe_default_pm_at=50)
    sdk = _modify_sdk()
    monkeypatch.setattr(billing, "_sdk", sdk)
    await _deliver(c, _setup_event(org_id, "pm_b", 100))
    await _deliver(c, _setup_event(org_id, "pm_c", 200))
    r = await _deliver(c, _own_write("cus_armed", "pm_b", 100, 300))
    assert r.json()["repaired"] is True and await _stored_pm(org_id) == "pm_c"
    assert sdk.calls[-1] == "pm_c"
    assert sdk.metadata[-1] == {"treg_card": "pm_c", "treg_card_chosen_at": "200"}
    # The repair's own echo matches the stored choice, so it settles.
    r = await _deliver(c, _own_write("cus_armed", "pm_c", 200, 301))
    assert r.json()["repaired"] is False and len(sdk.calls) == 3


async def test_no_database_transaction_is_open_during_the_stripe_write(c: AsyncClient,
                                                                         monkeypatch):
    org_id, _ = await _org(c)
    await _armed(org_id, stripe_default_pm_at=100)
    with _connections_held_by_task() as held:
        async with session_maker() as db:
            async def sdk(fn, /, **kw):
                assert held() == 0, "a Stripe call must not hold a database connection"
                return {"id": kw["id"]}

            monkeypatch.setattr(billing, "_sdk", sdk)
            assert await billing._set_default_pm(db, org_id, "pm_new", chosen_at=200) is True
            # A redelivery changes nothing and still releases the connection before Stripe.
            assert await billing._set_default_pm(db, org_id, "pm_new", chosen_at=200) is False


async def test_a_customer_is_found_by_its_treg_org_metadata(c: AsyncClient, monkeypatch):
    org_id, _ = await _org(c)
    await _armed(org_id)
    monkeypatch.setattr(billing, "_sdk", _modify_sdk())
    event = _customer_updated("cus_armed", "pm_portal", 200)
    event["data"]["object"]["metadata"] = {"treg_org_id": str(org_id)}
    assert (await _deliver(c, event)).json()["changed"] is True
    # Metadata naming an org whose customer is another one is not trusted.
    event = _customer_updated("cus_other", "pm_elsewhere", 300, before="pm_portal")
    event["data"]["object"]["metadata"] = {"treg_org_id": str(org_id)}
    assert (await _deliver(c, event)).json()["handled"] is False
    assert await _stored_pm(org_id) == "pm_portal"


async def test_a_failed_stripe_default_sync_is_retried_by_redelivery(c: AsyncClient, monkeypatch):
    """If treg stores the card but Stripe keeps the old default, a later portal pick of that old
    card is no change Stripe reports. The delivery fails so Stripe sends it again."""
    org_id, _ = await _org(c)
    await _armed(org_id)
    down = _modify_sdk(stripe.APIConnectionError("down"))
    monkeypatch.setattr(billing, "_sdk", down)
    r = await _deliver(c, _setup_event(org_id, "pm_treg", 200))
    assert r.status_code >= 500 and await _stored_pm(org_id) == "pm_treg"
    up = _modify_sdk()
    monkeypatch.setattr(billing, "_sdk", up)
    r = await _deliver(c, _setup_event(org_id, "pm_treg", 200))
    assert r.status_code == 200 and up.calls == ["pm_treg"]
    # A card Stripe refuses for good is not retried forever.
    monkeypatch.setattr(billing, "_sdk", _modify_sdk(stripe.InvalidRequestError(
        "not attached", param="invoice_settings[default_payment_method]", http_status=400)))
    assert (await _deliver(c, _setup_event(org_id, "pm_refused", 300))).status_code == 200


async def test_a_redelivered_treg_save_older_than_a_portal_pick_is_not_sent_to_stripe(
        c: AsyncClient, monkeypatch):
    org_id, _ = await _org(c)
    await _armed(org_id)
    monkeypatch.setattr(billing, "_sdk", _modify_sdk(stripe.APIConnectionError("down")))
    await _deliver(c, _setup_event(org_id, "pm_treg", 200))
    await _deliver(c, _customer_updated("cus_armed", "pm_portal", 300, before="pm_armed"))
    sdk = _modify_sdk()
    monkeypatch.setattr(billing, "_sdk", sdk)
    assert (await _deliver(c, _setup_event(org_id, "pm_treg", 200))).status_code == 200
    assert sdk.calls == [] and await _stored_pm(org_id) == "pm_portal"


async def test_an_automatic_payment_is_not_a_new_card_choice(c: AsyncClient, monkeypatch):
    org_id, _ = await _org(c)
    await _armed(org_id)
    monkeypatch.setattr(billing, "_sdk", _no_sdk)
    await _set_org(org_id, stripe_default_pm="pm_portal")
    r = await _deliver(c, _pi_event(org_id, pi="pi_auto_old_card", auto="1"))
    assert r.status_code == 200 and await _stored_pm(org_id) == "pm_portal"


async def test_a_card_added_in_the_portal_re_arms_a_policy_waiting_for_one(c: AsyncClient,
                                                                           monkeypatch):
    org_id, owner = await _org(c)
    await _armed(org_id, stripe_default_pm=None, autotopup_enabled=False,
                 autotopup_disabled_reason="no_card")
    monkeypatch.setattr(billing, "_sdk", _no_sdk)
    await _deliver(c, _customer_updated("cus_armed", "pm_portal", 200, before=None))
    state = (await c.get("/billing", headers=_h(owner))).json()["autotopup"]
    assert state["enabled"] is True and state["disabled_reason"] is None


@pytest.mark.parametrize("previous", [
    {"invoice_settings": {"footer": "x"}}, {}], ids=["other_setting", "no_invoice_settings"])
async def test_other_customer_changes_leave_the_card_alone(c: AsyncClient, monkeypatch, previous):
    org_id, _ = await _org(c)
    await _armed(org_id)
    monkeypatch.setattr(billing, "_sdk", _no_sdk)
    event = _customer_updated("cus_armed", "pm_other", 200)
    event["data"]["previous_attributes"] = previous
    assert (await _deliver(c, event)).json()["handled"] is False
    assert await _stored_pm(org_id) == "pm_armed"


async def test_a_card_removed_in_the_portal_is_forgotten(c: AsyncClient, monkeypatch):
    org_id, owner = await _org(c)
    await _armed(org_id)
    monkeypatch.setattr(billing, "_sdk", _no_sdk)

    async def no_email(*args, **kwargs):
        return None

    monkeypatch.setattr(billing.email_mod, "send_autotopup_disabled", no_email)
    other = {"id": "evt_d1", "type": "payment_method.detached", "created": 200,
             "data": {"object": {"id": "pm_other", "customer": None}}}
    assert (await _deliver(c, other)).json()["handled"] is False
    mine = {**other, "id": "evt_d2", "data": {**other["data"], "object": {"id": "pm_armed",
                                                                         "customer": None}}}
    assert (await _deliver(c, mine)).json()["card_removed"] is True
    assert await _stored_pm(org_id) is None
    state = (await c.get("/billing", headers=_h(owner))).json()["autotopup"]
    assert state["enabled"] is False and state["disabled_reason"] == "no_card"


@pytest.mark.parametrize("missing", [False, True], ids=["detached", "deleted"])
async def test_auto_topup_never_charges_a_detached_card(c: AsyncClient, monkeypatch, missing):
    """The charge-time check holds even when the detach webhook is late or lost."""
    org_id, owner = await _org(c)
    await _armed(org_id)
    sdk = _invoice_sdk()
    sdk.state["pm_customer"] = None

    async def detached(fn, /, **kw):
        if missing and fn == billing.stripe_adapter.PAYMENT_METHOD_RETRIEVE:
            raise stripe.InvalidRequestError("No such PaymentMethod", param="id",
                                             code="resource_missing", http_status=404)
        return await sdk(fn, **kw)

    monkeypatch.setattr(billing, "_sdk", detached)
    assert (await _attempt(org_id))["reason"] == "no_card"
    assert [fn for fn, _ in sdk.calls] == ([] if missing else
                                           [billing.stripe_adapter.PAYMENT_METHOD_RETRIEVE])
    assert await _stored_pm(org_id) is None
    state = (await c.get("/billing", headers=_h(owner))).json()["autotopup"]
    assert state["enabled"] is False and state["disabled_reason"] == "no_card"


async def test_auto_topup_charges_nothing_when_stripe_cannot_check_the_card(c: AsyncClient,
                                                                            monkeypatch):
    org_id, owner = await _org(c)
    await _armed(org_id)

    async def outage(fn, /, **kw):
        assert fn == billing.stripe_adapter.PAYMENT_METHOD_RETRIEVE
        raise stripe.APIConnectionError("down")

    monkeypatch.setattr(billing, "_sdk", outage)
    assert (await _attempt(org_id))["reason"] == "stripe_unavailable"
    state = (await c.get("/billing", headers=_h(owner))).json()["autotopup"]
    assert await _stored_pm(org_id) == "pm_armed" and state["failures"] == 0


@pytest.mark.parametrize("refused_at", ["create", "pay"])
async def test_a_removed_card_pauses_as_no_card_not_unconfirmed(c: AsyncClient, monkeypatch,
                                                                refused_at):
    """Stripe refuses a card no longer attached to the customer, so nothing was charged. Calling
    it unconfirmed sent teams to support; the fix is a new card, which re-arms."""
    org_id, owner = await _org(c)
    await _armed(org_id)
    gone = stripe.InvalidRequestError(
        "The customer does not have a payment method with the ID pm_armed.", param="payment_method",
        http_status=400)
    sdk = _invoice_sdk(pay_error=gone if refused_at == "pay" else None)

    async def detached(fn, /, **kw):
        if refused_at == "create" and fn == billing.stripe_adapter.INVOICE_CREATE:
            raise gone
        return await sdk(fn, **kw)

    monkeypatch.setattr(billing, "_sdk", detached)
    notices = []

    async def disabled_notice(*args, **kwargs):
        notices.append(args)

    monkeypatch.setattr(billing.email_mod, "send_autotopup_disabled", disabled_notice)
    assert (await _attempt(org_id))["reason"] == "no_card"
    body = (await c.get("/billing", headers=_h(owner))).json()
    assert body["card_on_file"] is False
    assert body["autotopup"]["enabled"] is False and body["autotopup"]["disabled_reason"] == "no_card"
    assert body["autotopup"]["failures"] == 0
    assert len(notices) == 1 and notices[0][2] == "no_card"
    assert sdk.state["charge_count"] == 0
    assert sdk.state["status"] == ("void" if refused_at == "pay" else "draft")
    await _setup(c, org_id, "pm_new")
    state = (await c.get("/billing", headers=_h(owner))).json()["autotopup"]
    assert state["enabled"] is True and state["disabled_reason"] is None


@pytest.mark.parametrize("meanwhile, enabled, reason, card", [
    ({"stripe_default_pm": "pm_new"}, True, None, True),           # a new card is already the fix
    ({"autotopup_enabled": False}, False, None, False),            # a deliberate off stays one
])
async def test_a_removed_card_respects_what_changed_while_stripe_answered(
        c: AsyncClient, monkeypatch, meanwhile, enabled, reason, card):
    org_id, owner = await _org(c)
    await _armed(org_id)
    gone = stripe.InvalidRequestError(
        "The customer does not have a payment method with the ID pm_armed.", param="payment_method",
        http_status=400)

    async def refused(fn, /, **kw):
        if fn == billing.stripe_adapter.INVOICE_CREATE:
            await _set_org(org_id, **meanwhile)
            raise gone
        return await _invoice_sdk()(fn, **kw)

    monkeypatch.setattr(billing, "_sdk", refused)
    notices = []

    async def disabled_notice(*args, **kwargs):
        notices.append(args)

    monkeypatch.setattr(billing.email_mod, "send_autotopup_disabled", disabled_notice)
    assert (await _attempt(org_id))["reason"] == "no_card"
    body = (await c.get("/billing", headers=_h(owner))).json()
    assert body["card_on_file"] is card and not notices
    assert body["autotopup"]["enabled"] is enabled
    assert body["autotopup"]["disabled_reason"] is reason
    await _setup(c, org_id, "pm_later")
    assert (await c.get("/billing", headers=_h(owner))).json()["autotopup"]["enabled"] is enabled


async def test_invoice_lookup_starts_before_last_auto_credit_not_later_manual_credit(
        c: AsyncClient, monkeypatch):
    org_id, _ = await _org(c)
    await _armed(org_id)
    async with session_maker() as db:
        await ledger.topup(db, org_id, 10_000_000, "pi_prior_auto", meta={"auto": True})
        await db.commit()
        auto_credit_at = await billing._last_auto_credit_at(db, org_id)
        await ledger.topup(db, org_id, 10_000_000, "pi_later_manual", meta={"source": "stripe"})
        await db.commit()
        assert await billing._last_auto_credit_at(db, org_id) == auto_credit_at
    await _set_org(org_id, balance_micro=100)
    sdk = _invoice_sdk()
    monkeypatch.setattr(billing, "_sdk", sdk)
    assert (await _attempt(org_id))["ok"] is True
    lookups = [kw for fn, kw in sdk.calls if fn == billing.stripe_adapter.INVOICE_LIST]
    assert lookups[0]["created"] == {
        "gte": int(auto_credit_at.replace(tzinfo=timezone.utc).timestamp()) - 86400
    }


async def test_auto_topup_pay_error_then_retry_pays_same_invoice(c: AsyncClient, monkeypatch):
    org_id, owner = await _org(c)
    await _armed(org_id)
    sdk = _invoice_sdk()
    first_pay = True

    async def flaky_sdk(fn, /, **kw):
        nonlocal first_pay
        if fn == billing.stripe_adapter.INVOICE_PAY and first_pay:
            first_pay = False
            raise RuntimeError("payment request did not reach Stripe")
        return await sdk(fn, **kw)

    monkeypatch.setattr(billing, "_sdk", flaky_sdk)
    assert (await _attempt(org_id))["reason"] == "stripe_unconfirmed"
    await _set_org(org_id, autotopup_last_attempt_at=None)
    assert (await _attempt(org_id))["ok"] is True
    assert sdk.state["invoice_count"] == sdk.state["item_count"] == sdk.state["charge_count"] == 1
    body = (await c.get(f"/orgs/{org_id}/balance", headers=_h(owner))).json()
    assert body["balance_micro"] == 100 + 10_000_000


async def test_auto_topup_lost_charge_reply_and_failed_lookup_never_recharges(c: AsyncClient,
                                                                               monkeypatch):
    org_id, owner = await _org(c)
    await _armed(org_id)
    sdk = _invoice_sdk("pi_lost_reply")
    lost_reply = True
    fail_lookup = False

    async def flaky_sdk(fn, /, **kw):
        nonlocal lost_reply
        if fn == billing.stripe_adapter.INVOICE_LIST and fail_lookup:
            raise RuntimeError("Stripe list unavailable")
        result = await sdk(fn, **kw)
        if fn == billing.stripe_adapter.INVOICE_PAY and lost_reply:
            lost_reply = False
            raise RuntimeError("reply lost after charge")
        return result

    monkeypatch.setattr(billing, "_sdk", flaky_sdk)
    assert (await _attempt(org_id))["reason"] == "stripe_unconfirmed"
    assert sdk.state["charge_count"] == 1
    fail_lookup = True
    await _set_org(org_id, autotopup_last_attempt_at=None)
    assert (await _attempt(org_id))["reason"] == "stripe_unconfirmed"
    assert sdk.state["charge_count"] == 1
    fail_lookup = False
    await _set_org(org_id, autotopup_last_attempt_at=None)
    assert (await _attempt(org_id))["ok"] is True
    assert sdk.state["invoice_count"] == sdk.state["item_count"] == sdk.state["charge_count"] == 1
    body = (await c.get(f"/orgs/{org_id}/balance", headers=_h(owner))).json()
    assert body["balance_micro"] == 100 + 10_000_000


async def test_auto_topup_recovered_draft_does_not_add_a_second_item(c: AsyncClient, monkeypatch):
    org_id, _ = await _org(c)
    await _armed(org_id)
    key = billing._idempotency_key(org_id, 10_000_000, 0, "pm_armed")
    sdk = _invoice_sdk()
    sdk.state["invoice"] = {"id": "in_auto_1", "status": "draft",
                            "metadata": {"treg_attempt": key, "treg_attempt_base": key,
                                         "treg_attempt_generation": "0"}}
    sdk.state["item"] = {"id": "ii_auto_1", "metadata": {"treg_attempt": key}}
    monkeypatch.setattr(billing, "_sdk", sdk)
    assert (await _attempt(org_id))["ok"] is True
    assert sdk.state["invoice_count"] == sdk.state["item_count"] == 0
    assert sdk.state["charge_count"] == 1


async def test_auto_topup_finalized_invoice_pays_its_unconfirmed_intent(c: AsyncClient,
                                                                         monkeypatch):
    org_id, _ = await _org(c)
    await _armed(org_id)
    key = billing._idempotency_key(org_id, 10_000_000, 0, "pm_armed")
    sdk = _invoice_sdk()
    sdk.state["status"] = "open"
    sdk.state["prepay_pi"] = True
    sdk.state["invoice"] = {"id": "in_auto_1", "status": "open",
                            "metadata": {"treg_attempt": key, "treg_attempt_base": key,
                                         "treg_attempt_generation": "0"}}
    monkeypatch.setattr(billing, "_sdk", sdk)
    assert (await _attempt(org_id))["ok"] is True
    assert sdk.state["invoice_count"] == sdk.state["item_count"] == 0
    assert sdk.state["charge_count"] == 1


async def test_auto_topup_void_invoice_gets_new_generation_after_failure_counter_reset(
        c: AsyncClient, monkeypatch):
    org_id, _ = await _org(c)
    await _armed(org_id, autotopup_failures=0)
    base = billing._idempotency_key(org_id, 10_000_000, 0, "pm_armed")
    sdk = _invoice_sdk()
    sdk.state["prior_invoices"] = [{"id": "in_old_void", "status": "void",
                                    "metadata": {"treg_attempt_base": base,
                                                 "treg_attempt_generation": "0"}}]
    monkeypatch.setattr(billing, "_sdk", sdk)
    assert (await _attempt(org_id))["ok"] is True
    assert sdk.state["invoice_count"] == sdk.state["charge_count"] == 1
    assert sdk.state["invoice"]["metadata"]["treg_attempt_generation"] == "1"


async def test_auto_topup_invoice_lookup_pages_until_attempt_found(monkeypatch):
    calls = []

    async def list_pages(fn, /, **kw):
        calls.append((fn, kw))
        if "starting_after" not in kw:
            return {"data": [{"id": "in_newer", "metadata": {}}], "has_more": True}
        return {"data": [{"id": "in_old", "status": "open",
                          "metadata": {"treg_attempt_base": "wanted",
                                       "treg_attempt_generation": "0"}}],
                "has_more": False}

    monkeypatch.setattr(billing, "_sdk", list_pages)
    invoice, generation = await billing._attempt_invoice("cus_test", "wanted", 1)
    assert invoice["id"] == "in_old" and generation == 0
    assert calls[1][1]["starting_after"] == "in_newer"


async def test_auto_topup_invoice_lookup_refuses_duplicate_attempts(monkeypatch):
    async def duplicates(fn, /, **kw):
        metadata = {"treg_attempt_base": "wanted", "treg_attempt_generation": "0"}
        return {"data": [{"id": "in_one", "metadata": metadata},
                         {"id": "in_two", "metadata": metadata}],
                "has_more": False}

    monkeypatch.setattr(billing, "_sdk", duplicates)
    with pytest.raises(ValueError, match="multiple Stripe invoices"):
        await billing._attempt_invoice("cus_test", "wanted", 1)


async def test_auto_topup_requires_action_voids_invoice(c: AsyncClient, monkeypatch):
    org_id, owner = await _org(c)
    await _armed(org_id)
    sdk = _invoice_sdk(pi_status="requires_action")
    monkeypatch.setattr(billing, "_sdk", sdk)
    result = await _attempt(org_id)
    assert result["reason"] == "authentication_required"
    assert sdk.state["status"] == "void"
    assert (await c.get(f"/orgs/{org_id}/balance", headers=_h(owner))).json()["balance_micro"] == 100


async def test_new_card_clears_old_3ds_invoice_before_charging(c: AsyncClient, monkeypatch):
    org_id, owner = await _org(c)
    await _armed(org_id)
    err = stripe.CardError("authentication required", param=None, code="authentication_required")
    err.error = stripe.ErrorObject.construct_from(
        {"code": "authentication_required", "payment_intent": {"id": "pi_auto_1"}}, "sk_test")
    first = _invoice_sdk(pay_error=err, pi_status="requires_action")
    monkeypatch.setattr(billing, "_sdk", first)
    assert (await _attempt(org_id))["reason"] == "authentication_required"
    assert first.state["status"] == "void"
    old_invoice = {**first.state["invoice"], "id": "in_old_3ds", "status": "open",
                   "payments": {"data": [{"payment": {"payment_intent": "pi_auto_1"}}]}}
    replacement = _invoice_sdk("pi_replacement", payment_method="pm_replacement")

    async def sdk(fn, /, **kw):
        if fn == billing.stripe_adapter.INVOICE_LIST:
            return {"data": [old_invoice] + ([replacement.state["invoice"]]
                                            if replacement.state["invoice"] else []),
                    "has_more": False}
        if fn == billing.stripe_adapter.INVOICE_RETRIEVE and kw["id"] == "in_old_3ds":
            return old_invoice
        if fn == billing.stripe_adapter.PAYMENT_INTENT_RETRIEVE and kw["id"] == "pi_auto_1":
            return {"id": "pi_auto_1", "status": "requires_action"}
        if fn == billing.stripe_adapter.INVOICE_VOID and kw["invoice"] == "in_old_3ds":
            old_invoice["status"] = "void"
            return old_invoice
        return await replacement(fn, **kw)

    await _set_org(org_id, stripe_default_pm="pm_replacement", autotopup_enabled=True,
                   autotopup_last_attempt_at=None)
    monkeypatch.setattr(billing, "_sdk", sdk)
    assert (await _attempt(org_id))["ok"] is True
    assert old_invoice["status"] == "void"
    assert replacement.state["invoice_count"] == replacement.state["charge_count"] == 1
    assert (await c.get(f"/orgs/{org_id}/balance", headers=_h(owner))).json()[
        "balance_micro"] == 100 + 10_000_000


async def test_auto_topup_declined_status_voids_invoice(c: AsyncClient, monkeypatch):
    org_id, owner = await _org(c)
    await _armed(org_id)
    sdk = _invoice_sdk(pi_status="requires_payment_method")
    monkeypatch.setattr(billing, "_sdk", sdk)
    result = await _attempt(org_id)
    assert result["reason"] == "status_requires_payment_method"
    assert sdk.state["status"] == "void"
    assert (await c.get(f"/orgs/{org_id}/balance", headers=_h(owner))).json()["balance_micro"] == 100


async def test_auto_topup_processing_payment_is_not_voided_or_repaid(c: AsyncClient, monkeypatch):
    org_id, owner = await _org(c)
    await _armed(org_id)
    sdk = _invoice_sdk(pi_status="processing")
    monkeypatch.setattr(billing, "_sdk", sdk)
    assert (await _attempt(org_id))["reason"] == "stripe_unconfirmed"
    assert sdk.state["status"] == "open" and sdk.state["charge_count"] == 1
    await _set_org(org_id, autotopup_last_attempt_at=None)
    assert (await _attempt(org_id))["reason"] == "stripe_unconfirmed"
    assert sdk.state["charge_count"] == 1
    assert (await c.get(f"/orgs/{org_id}/balance", headers=_h(owner))).json()["balance_micro"] == 100


def test_the_idempotency_key_collapses_a_burst_but_not_a_changed_card(monkeypatch):
    """Stripe ERRORS on a reused key whose parameters changed, so the key has to cover everything that
    can change. Same crossing + same card = one charge no matter how many callers notice the dip; a
    replaced card must not inherit the poisoned key of the decline that caused the replacement.
    (Found live: swapping the card after a failure died on "keys for idempotent requests can only be
    used with the same parameters".)"""
    burst = {billing._idempotency_key(1, 10_000_000, 0, "pm_a") for _ in range(5)}
    assert len(burst) == 1
    assert billing._idempotency_key(1, 10_000_000, 0, "pm_b") not in burst   # a different card
    assert billing._idempotency_key(1, 10_000_000, 1, "pm_a") not in burst   # a later crossing
    assert billing._idempotency_key(2, 10_000_000, 0, "pm_a") not in burst   # a different org
    assert billing._idempotency_key(1, 25_000_000, 0, "pm_a") not in burst   # a different amount
    assert billing._idempotency_key(1, 10_000_000, 0, "pm_a", 1) not in burst  # confirmed failure
    monkeypatch.setattr(billing, "_now", lambda: datetime(2027, 1, 1))
    assert billing._idempotency_key(1, 10_000_000, 0, "pm_a") in burst  # unresolved at midnight


@pytest.mark.parametrize("over,reason", [
    (lambda: {"autotopup_consented_at": None}, "no_consent"),
    (lambda: {"stripe_default_pm": None}, "no_card"),
    # A burst of calls noticing the same low balance must not each fire a charge; the cooldown is
    # stamped in the DB, so it also holds across web workers.
    (lambda: {"autotopup_last_attempt_at": billing._now() - timedelta(seconds=60)}, "cooldown"),
    # Re-read under the lock: a manual top-up (or the winner of a race) may have already funded it.
    (lambda: {"balance_micro": 50_000_000}, "above_threshold"),
], ids=["no_consent", "no_card", "cooldown", "above_threshold"])
async def test_auto_topup_refuses_without_charging(c: AsyncClient, monkeypatch, over, reason):
    org_id, _ = await _org(c)
    await _armed(org_id, **over())
    monkeypatch.setattr(billing, "_sdk", _no_sdk)
    assert (await _attempt(org_id))["reason"] == reason


async def _funded_under_hold(org_id: int) -> tuple[int, str]:
    """A team whose money is above its threshold while one call's hold is open and its balance
    column, the hold taken out, is below it. Returns what it has and the hold's call id."""
    async with session_maker() as db:
        await ledger.topup(db, org_id, 6_000_000, "pi_funding")
        await db.commit()
        has = await ledger.balance_of(db, org_id)
        call_id = await ledger.reserve(db, org_id, "prov.endpoint", 1_000_000)
        column = await ledger.balance_of(db, org_id)
        assert column <= has - 1_000_000
    await _armed(org_id, balance_micro=column, autotopup_threshold_micro=has - 500_000)
    return has, call_id


async def test_a_hold_alone_never_charges_the_card(c: AsyncClient, monkeypatch):
    """A hold is money set aside for a call in flight, not money spent: it comes back when the
    call settles for less. It must not take the team under its threshold by itself."""
    org_id, owner = await _org(c)
    has, call_id = await _funded_under_hold(org_id)
    monkeypatch.setattr(billing, "_sdk", _no_sdk)
    result = await _attempt(org_id)
    assert result["reason"] == "above_threshold" and result["balance_micro"] == has, result
    async with session_maker() as db:
        assert (await db.get(Org, org_id)).autotopup_last_attempt_at is None
        # The hold closes once: settled for less, the rest returns, and a second close moves nothing.
        settled = await ledger.settle(db, call_id, 2_000)
        assert 0 < settled < 1_000_000
        assert await ledger.release(db, call_id) == 0
        assert await ledger.balance_of(db, org_id) == has - settled
        assert await ledger.open_holds_of(db, org_id) == []
    assert (await _attempt(org_id))["reason"] == "above_threshold"


async def test_a_call_refused_for_balance_still_refills_under_open_holds(c: AsyncClient, monkeypatch):
    """Open holds are out of a refused call's reach: that ask is answered without them."""
    org_id, owner = await _org(c)
    has, call_id = await _funded_under_hold(org_id)
    sdk = _invoice_sdk()
    monkeypatch.setattr(billing, "_sdk", sdk)
    async with session_maker() as db:
        result = await billing.attempt_auto_topup(db, org_id, refused=True)
    assert result["ok"] is True, result
    assert sdk.state["charge_count"] == 1


async def test_a_refused_call_refills_when_the_money_sits_in_the_allowance_hold(c: AsyncClient, monkeypatch):
    """Money in the allowance hold that no call can reach (a counter lost with the store, calls in
    flight) must not answer a refused call with `above_threshold`."""
    from treg.models import Hold

    org_id, owner = await _org(c)
    await _armed(org_id, balance_micro=1_000_000)
    async with session_maker() as db:
        db.add(Hold(id=f"allowance:{org_id}", org_id=org_id, amount_micro=20_000_000, allowance=True))
        await db.commit()
    monkeypatch.setattr(billing, "_sdk", _no_sdk)
    assert (await _attempt(org_id))["reason"] == "above_threshold"
    sdk = _invoice_sdk()
    monkeypatch.setattr(billing, "_sdk", sdk)
    async with session_maker() as db:
        result = await billing.attempt_auto_topup(db, org_id, refused=True)
    assert result["ok"] is True, result


async def test_a_refusal_during_a_running_check_gets_its_own_decision(c: AsyncClient, monkeypatch):
    org_id, owner = await _org(c)
    await _funded_under_hold(org_id)
    asked: list[bool] = []
    running, go_on = asyncio.Event(), asyncio.Event()

    async def attempt(db, oid, *, refused=False):
        asked.append(refused)
        if not refused:
            running.set()
            await go_on.wait()
        return {"ok": False, "reason": "above_threshold" if not refused else "cooldown"}

    monkeypatch.setattr(billing, "attempt_auto_topup", attempt)
    async with session_maker() as db:
        org = await db.get(Org, org_id)
    assert billing.maybe_schedule_autotopup(org) is True
    await running.wait()
    assert billing.maybe_schedule_autotopup(org, refused=True) is False
    go_on.set()
    for _ in range(20):
        await asyncio.sleep(0)
        if org_id not in billing._scheduled:
            break
    assert asked == [False, True]
    assert org_id not in billing._scheduled and org_id not in billing._refused_pending
    # Found above its threshold a moment ago, the team's next refused call is still asked at once.
    assert billing.maybe_schedule_autotopup(org) is False
    assert billing.maybe_schedule_autotopup(org, refused=True) is True
    await asyncio.sleep(0.05)
    assert asked == [False, True, True]


async def test_calls_under_open_holds_start_one_check_not_one_each(c: AsyncClient, monkeypatch):
    """The balance column is under the threshold while the holds are open, so the in-memory test
    passes on every call; the answer is `above_threshold` each time and stamps no cooldown."""
    org_id, owner = await _org(c)
    await _funded_under_hold(org_id)
    monkeypatch.setattr(billing, "_sdk", _no_sdk)
    attempt, sessions = billing.attempt_auto_topup, []

    async def counted(db, oid, **kw):
        sessions.append(oid)
        return await attempt(db, oid, **kw)

    monkeypatch.setattr(billing, "attempt_auto_topup", counted)
    async with session_maker() as db:
        org = await db.get(Org, org_id)
    for _ in range(50):
        billing.maybe_schedule_autotopup(org)
        await asyncio.sleep(0.01)
    assert len(sessions) == 1
    # The wait ends by itself: once it has passed, the next call is checked again.
    billing._above_until[org_id] = time.monotonic() - 1
    assert billing.maybe_schedule_autotopup(org) is True
    await asyncio.sleep(0.05)
    assert len(sessions) == 2


async def test_a_burst_under_the_threshold_charges_once_with_holds_open(c: AsyncClient, monkeypatch):
    org_id, owner = await _org(c)
    has, call_id = await _funded_under_hold(org_id)
    await _set_org(org_id, autotopup_threshold_micro=has + 1_000_000)
    sdk = _invoice_sdk()
    monkeypatch.setattr(billing, "_sdk", sdk)
    results = await asyncio.gather(*(_attempt(org_id) for _ in range(8)))
    assert [r["ok"] for r in results].count(True) == 1, results
    assert {r["reason"] for r in results if not r["ok"]} == {"cooldown"}
    assert sdk.state["invoice_count"] == 1 and sdk.state["charge_count"] == 1
    async with session_maker() as db:
        assert await ledger.release(db, call_id) > 0
        assert await ledger.release(db, call_id) == 0
        assert await ledger.balance_of(db, org_id) == has + 10_000_000
        assert await ledger.open_holds_of(db, org_id) == []


async def test_auto_topup_stops_at_the_monthly_cap(c: AsyncClient, monkeypatch):
    org_id, _ = await _org(c)
    await _armed(org_id, autotopup_monthly_cap_micro=15_000_000)
    monkeypatch.setattr(billing, "_sdk", _invoice_sdk("pi_cap_1"))
    assert (await _attempt(org_id))["ok"] is True          # $10 of a $15 cap
    await _set_org(org_id, autotopup_last_attempt_at=None, balance_micro=100)
    monkeypatch.setattr(billing, "_sdk", _no_sdk)
    result = await _attempt(org_id)                        # a second $10 would exceed it
    assert result["reason"] == "monthly_cap"
    assert result["spent_micro"] == 10_000_000 and result["cap_micro"] == 15_000_000


async def test_an_unchosen_monthly_cap_never_holds_a_charge(c: AsyncClient):
    org_id, _ = await _org(c)
    await _armed(org_id, autotopup_monthly_cap_micro=0)
    async with session_maker() as db:
        org = await db.get(Org, org_id)
        prefs = billing.autotopup_prefs(org)
        assert prefs["monthly_cap_micro"] == 0
        assert not billing.autotopup_cap_reached(prefs, 10**12)


async def test_inline_auto_charge_emits_one_topup_completed(c: AsyncClient, monkeypatch, posthog_events):
    org_id, _ = await _org(c)
    await _armed(org_id)
    monkeypatch.setattr(billing, "_sdk", _invoice_sdk("pi_auto_event"))
    assert (await _attempt(org_id))["ok"] is True
    monkeypatch.setattr(billing, "_sdk", _no_sdk)
    event = _pi_event(org_id, pi="pi_auto_event", cents=1000, auto="1")
    assert (await _deliver(c, event)).json()["credited"] is False

    done = await posthog_events("topup_completed")
    assert len(done) == 1, done
    props = done[0]["properties"]
    assert props["auto"] is True and props["amount_micro"] == 10_000_000
    assert props["balance_after_micro"] == 100 + 10_000_000
    assert props["$groups"] == {"team": props["org"]} and props["org"]
    assert props["$set"] == {"email": "billing@superdesign.dev"}


async def test_billing_state_says_when_the_monthly_cap_holds_the_next_charge(c: AsyncClient, monkeypatch):
    org_id, _ = await _org(c)
    await _armed(org_id, autotopup_monthly_cap_micro=15_000_000)
    monkeypatch.setattr(billing, "_sdk", _invoice_sdk("pi_cap_state"))
    async with session_maker() as db:
        assert (await billing.billing_state(db, await db.get(Org, org_id)))["autotopup"]["cap_reached"] is False
    assert (await _attempt(org_id))["ok"] is True          # $10 of $15: the next $10 would pass it
    async with session_maker() as db:
        assert (await billing.billing_state(db, await db.get(Org, org_id)))["autotopup"]["cap_reached"] is True


async def test_monthly_spend_counts_only_automatic_topups(c: AsyncClient, monkeypatch):
    """The cap bounds what happens WITHOUT a human. A person choosing to add funds is not that."""
    org_id, _ = await _org(c)
    async with session_maker() as db:
        await ledger.topup(db, org_id, 50_000_000, "pi_manual", meta={"auto": False})
        await ledger.topup(db, org_id, 10_000_000, "pi_auto", meta={"auto": True})
        await db.commit()
        assert await billing.monthly_autotopup_spend(db, org_id) == 10_000_000


@pytest.mark.parametrize("code, error_has_pi", [
    ("authentication_required", True), ("invoice_payment_intent_requires_action", False),
])
async def test_authentication_required_disables_autotopup_with_a_reason(
        c: AsyncClient, monkeypatch, code, error_has_pi):
    """3-D Secure requires Checkout with the customer present; cancel the failed auto invoice."""
    org_id, owner = await _org(c)
    await _armed(org_id)

    err = stripe.CardError("authentication required", param=None, code=code)
    error = {"code": code}
    if error_has_pi:
        error["payment_intent"] = {"id": "pi_needs_3ds"}
    err.error = stripe.ErrorObject.construct_from(error, "sk_test")
    sdk = _invoice_sdk(pay_error=err, pi_status="requires_action")
    sdk.state["prepay_pi"] = not error_has_pi
    monkeypatch.setattr(billing, "_sdk", sdk)
    result = await _attempt(org_id)
    assert result["reason"] == "authentication_required"
    state = (await c.get("/billing", headers=_h(owner))).json()["autotopup"]
    assert state["enabled"] is False
    assert state["disabled_reason"] == "authentication_required"
    assert state["recovery_payment_intent"] is None
    assert sdk.state["status"] == "void"


async def test_same_card_can_retry_after_confirmed_3ds_void(c: AsyncClient, monkeypatch):
    org_id, owner = await _org(c)
    await _armed(org_id)
    first = _invoice_sdk(pi_status="requires_action")
    monkeypatch.setattr(billing, "_sdk", first)
    assert (await _attempt(org_id))["reason"] == "authentication_required"
    assert first.state["status"] == "void"

    second = _invoice_sdk("pi_after_3ds")

    async def sdk(fn, /, **kw):
        if fn == billing.stripe_adapter.INVOICE_LIST:
            return {"data": [first.state["invoice"]] + ([second.state["invoice"]]
                                                 if second.state["invoice"] else []),
                    "has_more": False}
        return await second(fn, **kw)

    # A person may turn the consented policy back on without first completing a manual top-up.
    await _set_org(org_id, autotopup_enabled=True, autotopup_last_attempt_at=None)
    monkeypatch.setattr(billing, "_sdk", sdk)
    assert (await _attempt(org_id))["ok"] is True
    assert second.state["invoice_count"] == second.state["charge_count"] == 1
    assert (await c.get(f"/orgs/{org_id}/balance", headers=_h(owner))).json()[
        "balance_micro"] == 100 + 10_000_000


async def test_3ds_void_uncertainty_pauses_without_new_charge(c: AsyncClient, monkeypatch):
    org_id, owner = await _org(c)
    await _armed(org_id)
    first = _invoice_sdk(pi_status="requires_action")

    async def sdk(fn, /, **kw):
        if fn == billing.stripe_adapter.INVOICE_VOID:
            raise RuntimeError("Stripe unavailable")
        return await first(fn, **kw)

    monkeypatch.setattr(billing, "_sdk", sdk)
    assert (await _attempt(org_id))["reason"] == "stripe_unconfirmed"
    assert first.state["status"] == "open"
    state = (await c.get("/billing", headers=_h(owner))).json()["autotopup"]
    assert state["enabled"] is False and state["disabled_reason"] == "stripe_unconfirmed"
    await _set_org(org_id, autotopup_enabled=True, autotopup_last_attempt_at=None)
    assert (await _attempt(org_id))["reason"] == "stripe_unconfirmed"
    assert first.state["invoice_count"] == 1 and first.state["charge_count"] == 1


async def test_repeated_declines_disable_autotopup_after_max_attempts(c: AsyncClient, monkeypatch):
    org_id, owner = await _org(c)
    await _armed(org_id)

    err = stripe.CardError("card declined", param=None, code="card_declined")
    err.error = stripe.ErrorObject.construct_from({"code": "card_declined"}, "sk_test")
    sdk = _invoice_sdk(pay_error=err)
    monkeypatch.setattr(billing, "_sdk", sdk)
    limit = get_settings().autotopup_max_attempts
    for n in range(1, limit + 1):
        await _set_org(org_id, autotopup_last_attempt_at=None)  # skip the cooldown, not the counter
        result = await _attempt(org_id)
        if n < limit:
            assert result["failures"] == n, result
    state = (await c.get("/billing", headers=_h(owner))).json()["autotopup"]
    assert state["enabled"] is False and state["disabled_reason"].startswith("max_attempts")
    assert sdk.state["status"] == "void"


async def test_one_decline_reported_twice_counts_once(c: AsyncClient, monkeypatch):
    """The charge path sees the decline as Stripe's answer, and Stripe then sends the same decline
    as `payment_intent.payment_failed`, at least once."""
    org_id, owner = await _org(c)
    await _armed(org_id)
    err = stripe.CardError("card declined", param=None, code="card_declined")
    err.error = stripe.ErrorObject.construct_from({"code": "card_declined"}, "sk_test")
    sdk = _invoice_sdk("pi_declined", pay_error=err)
    monkeypatch.setattr(billing, "_sdk", sdk)
    assert (await _attempt(org_id))["failures"] == 1
    event = _pi_event(org_id, pi="pi_declined", kind="payment_intent.payment_failed",
                      metadata={}, customer="cus_armed",
                      last_payment_error={"code": "card_declined"})
    for _ in range(2):
        answer = (await _deliver(c, event)).json()
        assert answer["handled"] is True and answer.get("counted") is False, answer
    state = (await c.get("/billing", headers=_h(owner))).json()["autotopup"]
    assert state["failures"] == 1 and state["enabled"] is True

    # The next decline is another payment, on another invoice: it counts.
    await _set_org(org_id, autotopup_last_attempt_at=None)
    assert (await _attempt(org_id))["failures"] == 2


async def test_a_failed_invoice_stripe_will_not_void_still_reaches_the_limit(c: AsyncClient, monkeypatch):
    """Each later attempt finds the same open invoice under the same key. If those sightings did not
    count, auto top-up would stay on, never refilling and never telling the owner."""
    org_id, owner = await _org(c)
    await _armed(org_id)
    err = stripe.CardError("card declined", param=None, code="card_declined")
    err.error = stripe.ErrorObject.construct_from({"code": "card_declined"}, "sk_test")
    inner = _invoice_sdk("pi_stuck", pay_error=err, pi_status="requires_payment_method")
    inner.state["prepay_pi"] = True

    async def sdk(fn, /, **kw):
        if fn == billing.stripe_adapter.INVOICE_VOID:
            raise RuntimeError("Stripe refused the void")
        return await inner(fn, **kw)

    monkeypatch.setattr(billing, "_sdk", sdk)
    limit = get_settings().autotopup_max_attempts
    for n in range(1, limit + 1):
        await _set_org(org_id, autotopup_last_attempt_at=None)
        result = await _attempt(org_id)
        if n < limit:
            assert result["failures"] == n, result
    assert inner.state["invoice_count"] == 1 and inner.state["status"] == "open"
    state = (await c.get("/billing", headers=_h(owner))).json()["autotopup"]
    assert state["enabled"] is False and state["disabled_reason"].startswith("max_attempts")


async def test_a_redelivered_failure_event_counts_once(c: AsyncClient, monkeypatch):
    org_id, owner = await _org(c)
    await _armed(org_id)
    monkeypatch.setattr(billing, "_sdk", _no_sdk)
    event = _pi_event(org_id, pi="pi_auto_fail", kind="payment_intent.payment_failed", auto="1")
    event["data"]["object"]["last_payment_error"] = {"code": "card_declined"}
    for _ in range(3):
        await _deliver(c, event)
    assert (await c.get("/billing", headers=_h(owner))).json()["autotopup"]["failures"] == 1


async def test_a_failed_payment_webhook_counts_only_against_automatic_charges(c: AsyncClient, monkeypatch):
    """A human who saw a decline on the hosted page can just try again; an unattended charge that
    keeps failing has to stop by itself."""
    org_id, owner = await _org(c)
    await _armed(org_id)
    monkeypatch.setattr(billing, "_sdk", _no_sdk)
    manual = _pi_event(org_id, pi="pi_manual_fail", kind="payment_intent.payment_failed", auto="0")
    manual["data"]["object"]["last_payment_error"] = {"code": "card_declined"}
    await _deliver(c, manual)
    assert (await c.get("/billing", headers=_h(owner))).json()["autotopup"]["failures"] == 0
    auto = _pi_event(org_id, pi="pi_auto_fail", kind="payment_intent.payment_failed", auto="1")
    auto["data"]["object"]["last_payment_error"] = {"code": "card_declined"}
    await _deliver(c, auto)
    assert (await c.get("/billing", headers=_h(owner))).json()["autotopup"]["failures"] == 1


async def test_a_failed_authentication_webhook_disables_autotopup(c: AsyncClient, monkeypatch):
    org_id, owner = await _org(c)
    await _armed(org_id)
    monkeypatch.setattr(billing, "_sdk", _no_sdk)
    event = _pi_event(org_id, pi="pi_3ds_webhook", kind="payment_intent.payment_failed", auto="1")
    event["data"]["object"]["last_payment_error"] = {"code": "authentication_required"}
    r = await _deliver(c, event)
    assert r.json()["disabled"] == "authentication_required"
    state = (await c.get("/billing", headers=_h(owner))).json()["autotopup"]
    assert state["enabled"] is False and state["disabled_reason"] == "authentication_required"


@pytest.mark.parametrize("invoice_status, expected_reason, error_code", [
    ("open", "authentication_required", "authentication_required"),
    ("void", None, "invoice_payment_intent_requires_action"),
])
async def test_invoice_3ds_webhook_voids_or_ignores_late_failure(
        c: AsyncClient, monkeypatch, invoice_status, expected_reason, error_code):
    org_id, owner = await _org(c)
    await _armed(org_id)
    calls = []

    async def sdk(fn, /, **kw):
        calls.append(fn)
        if fn == billing.stripe_adapter.INVOICE_PAYMENT_LIST:
            return {"data": [{"invoice": "in_3ds"}]}
        if fn == billing.stripe_adapter.INVOICE_RETRIEVE:
            return {"id": "in_3ds", "status": invoice_status,
                    "metadata": {"treg_org_id": str(org_id), "treg_kind": "topup",
                                 "treg_auto": "1", "treg_attempt": "attempt"}}
        if fn == billing.stripe_adapter.PAYMENT_INTENT_RETRIEVE:
            return {"status": "requires_action"}
        if fn == billing.stripe_adapter.INVOICE_VOID:
            return {"id": "in_3ds", "status": "void"}
        pytest.fail(f"unexpected Stripe call: {fn}")

    monkeypatch.setattr(billing, "_sdk", sdk)
    event = _pi_event(org_id, pi="pi_3ds_invoice", kind="payment_intent.payment_failed",
                      metadata={}, customer="cus_armed")
    event["data"]["object"]["last_payment_error"] = {"code": error_code}
    r = await _deliver(c, event)
    assert r.status_code == 200, r.text
    state = (await c.get("/billing", headers=_h(owner))).json()["autotopup"]
    assert state["disabled_reason"] == expected_reason
    assert state["enabled"] is (expected_reason is None)
    assert (billing.stripe_adapter.INVOICE_VOID in calls) is (invoice_status == "open")


# ---- the fire-and-forget trigger ---------------------------------------------------------------
async def test_the_scheduler_hook_is_a_no_op_for_an_unarmed_org(c: AsyncClient, monkeypatch):
    """`maybe_schedule_autotopup` sits on a request path, so its cheap checks must reject before any
    task exists — an org with no card must cost a dict lookup, not a Stripe round-trip."""
    org_id, _ = await _org(c)
    monkeypatch.setattr(billing, "_sdk", _no_sdk)
    async with session_maker() as db:
        org = await db.get(Org, org_id)
        assert billing.maybe_schedule_autotopup(org) is False
        org.autotopup_enabled = True
        org.autotopup_consented_at = billing._now()
        assert billing.maybe_schedule_autotopup(org) is False  # still no card


async def test_the_scheduler_hook_fires_for_an_armed_low_org(c: AsyncClient, monkeypatch):
    org_id, _ = await _org(c)
    await _armed(org_id)
    fired: list[int] = []

    async def fake_run(oid, **_):
        fired.append(oid)
        billing._scheduled.discard(oid)

    monkeypatch.setattr(billing, "_run_autotopup", fake_run)
    async with session_maker() as db:
        org = await db.get(Org, org_id)
        assert billing.maybe_schedule_autotopup(org) is True
    import asyncio
    await asyncio.sleep(0)  # let the created task run
    assert fired == [org_id]


async def test_reading_the_balance_never_waits_on_stripe(c: AsyncClient, monkeypatch):
    """The balance endpoint is the trigger point until phase 3 hooks `reserve`. It must schedule, not
    await — a Stripe round-trip in a read path is latency an agent pays for nothing."""
    org_id, owner = await _org(c)
    await _armed(org_id)
    monkeypatch.setattr(billing, "_sdk", lambda *a, **k: pytest.fail("Stripe was called inline"))
    scheduled: list[int] = []
    monkeypatch.setattr(billing, "_run_autotopup", lambda oid, **_: scheduled.append(oid) or _noop())
    r = await c.get(f"/orgs/{org_id}/balance", headers=_h(owner))
    assert r.status_code == 200
    assert scheduled == [org_id]


async def _noop():
    return None


@contextmanager
def _connections_held_by_task():
    """Count the pool connections the calling task holds, on every engine, so a session billing
    opens for itself is caught as well as the caller's."""
    held = Counter()

    def checkout(connection, record, proxy):
        record.info["billing_test_owner"] = asyncio.current_task()
        held[record.info["billing_test_owner"]] += 1

    def checkin(connection, record):
        held[record.info.pop("billing_test_owner", None)] -= 1

    engines = {engine.sync_engine for engine in db_module._engines}
    for engine in engines:
        sa_event.listen(engine, "checkout", checkout)
        sa_event.listen(engine, "checkin", checkin)
    try:
        yield lambda: held[asyncio.current_task()]
    finally:
        for engine in engines:
            sa_event.remove(engine, "checkout", checkout)
            sa_event.remove(engine, "checkin", checkin)


async def _no_sdk(fn, /, **kw):
    """A Stripe call the test did not expect. Anything reaching here is a code path that would have
    hit the network in production."""
    raise AssertionError(f"unexpected Stripe call: {fn} {kw}")


async def _card_sync_only(fn, /, **kw):
    """Like `_no_sdk`, but lets a card saved in treg become the Stripe customer default."""
    if fn == billing.stripe_adapter.CUSTOMER_MODIFY:
        return {"id": kw["id"]}
    return await _no_sdk(fn, **kw)


# ---- product analytics (PostHog) ----------------------------------------------------------------
async def test_topup_completed_fires_once_across_redelivery(c: AsyncClient, monkeypatch):
    """One PostHog `topup_completed` per PaymentIntent — a webhook redelivery re-credits nothing
    and must re-emit nothing (same `fresh` guard as the receipt email)."""
    from treg import analytics
    org_id, _owner = await _org(c)
    monkeypatch.setattr(billing, "_sdk", _no_sdk)
    monkeypatch.setattr(get_settings(), "posthog_key", "phc_test_suite", raising=False)

    async def _no_post(batch):  # the flusher must not reach the real PostHog host
        pass
    monkeypatch.setattr(analytics, "_post", _no_post)
    analytics._queue.clear()

    event = _pi_event(org_id, pi="pi_analytics_once", cents=1500)
    assert (await _deliver(c, event)).json()["credited"] is True
    assert (await _deliver(c, event)).json()["credited"] is False

    done = [e for e in analytics._queue if e["event"] == "topup_completed"]
    assert len(done) == 1, "a redelivered webhook emitted a second revenue event"
    props = done[0]["properties"]
    assert props["amount_micro"] == 15_000_000  # canonical integer micro-USD
    assert props["auto"] is False
    assert props["balance_after_micro"] == get_settings().promo_grant_micro + 15_000_000
    assert props["$groups"] == {"team": props["org"]}
    assert done[0]["distinct_id"] == "billing@superdesign.dev"
    assert props["$set"] == {"email": "billing@superdesign.dev"}
    analytics._queue.clear()


async def test_analytics_outage_cannot_500_the_webhook(c: AsyncClient, monkeypatch):
    """A handler exception returns 500 ON PURPOSE (Stripe retries) — so analytics must be
    incapable of causing one, even when its own machinery breaks."""
    from treg import analytics
    org_id, _owner = await _org(c)
    monkeypatch.setattr(billing, "_sdk", _no_sdk)
    monkeypatch.setattr(get_settings(), "posthog_key", "phc_test_suite", raising=False)

    async def _no_post(batch):
        pass
    monkeypatch.setattr(analytics, "_post", _no_post)

    def _explode():
        raise RuntimeError("flusher scheduling broke")
    monkeypatch.setattr(analytics, "_ensure_flusher", _explode)

    r = await _deliver(c, _pi_event(org_id, pi="pi_analytics_broken", cents=500))
    assert r.status_code == 200 and r.json()["credited"] is True
    analytics._queue.clear()


# ---- Google Ads conversion tracking: first top-up ------------------------------------------------
async def test_first_topup_queues_exactly_one_ad_conversion(c, monkeypatch):
    """Stripe delivers at least once; a redelivery must not double-count the conversion."""
    monkeypatch.setattr(adsconv, "enabled", lambda: True)
    org_id, owner = await _org(c)
    monkeypatch.setattr(billing, "_sdk", _no_sdk)
    async with session_maker() as db:
        org = await db.get(Org, org_id)
        org.ad_gclid = "CLICK_PAID"
        db.add(org)
        await db.commit()

    event = _pi_event(org_id, pi="pi_ads_once", cents=2000)   # US$20.00
    assert (await _deliver(c, event)).status_code == 200
    assert (await _deliver(c, event)).status_code == 200      # the redelivery

    async with session_maker() as db:
        rows = (await db.execute(select(AdConversion).where(
            AdConversion.org_id == org_id,
            AdConversion.action == adsconv.ACTION_PAID))).scalars().all()
        assert len(rows) == 1
        assert rows[0].value_usd_micro == 20_000_000
        assert rows[0].dedupe_key == "pi_ads_once"


async def test_a_second_topup_queues_nothing_further(c, monkeypatch):
    """We measure becoming a payer, not revenue — a second, different payment adds no conversion."""
    monkeypatch.setattr(adsconv, "enabled", lambda: True)
    org_id, owner = await _org(c)
    monkeypatch.setattr(billing, "_sdk", _no_sdk)
    async with session_maker() as db:
        org = await db.get(Org, org_id)
        org.ad_gclid = "CLICK_PAID"
        db.add(org)
        await db.commit()

    assert (await _deliver(c, _pi_event(org_id, pi="pi_first", cents=2000))).status_code == 200
    assert (await _deliver(c, _pi_event(org_id, pi="pi_second", cents=5000))).status_code == 200

    async with session_maker() as db:
        rows = (await db.execute(select(AdConversion).where(
            AdConversion.org_id == org_id,
            AdConversion.action == adsconv.ACTION_PAID))).scalars().all()
        assert len(rows) == 1
        assert rows[0].dedupe_key == "pi_first"   # the FIRST payment is the one recorded


async def test_adsconv_commit_failure_cannot_500_or_break_the_webhook(c, monkeypatch):
    """A CRITICAL regression: if the ad-conversion `db.commit()` inside `_credit`'s try block fails
    for a reason unrelated to `adsconv.queue`'s own IntegrityError savepoint (a serialization
    failure, a connection blip — plausible under concurrent webhook redelivery), the session is left
    by SQLAlchemy in "pending rollback" state. `_on_payment_succeeded` immediately reuses the same
    `db` for `_set_default_pm`'s `db.get(Org, ...)`; without a rollback in the except block, that
    raises PendingRollbackError, which 500s the webhook and makes Stripe retry a payment
    the credit commit had ALREADY made durable. The webhook must still return 200, the credit
    must still stand, and the rest of the request (saving the default payment method) must still
    complete.

    The failing commit is targeted by CONTENT, not by ordinal: the first commit after the real
    `adsconv.queue` staged the `paid` conversion IS the ad-conversion commit inside `_credit`'s
    try block, whatever the commit count before it happens to be."""
    from sqlalchemy.ext.asyncio import AsyncSession as SAAsyncSession

    monkeypatch.setattr(adsconv, "enabled", lambda: True)
    org_id, owner = await _org(c)
    monkeypatch.setattr(billing, "_sdk", _no_sdk)
    async with session_maker() as db:
        org = await db.get(Org, org_id)
        org.ad_gclid = "CLICK_PAID"  # gives adsconv.queue something to write, so its commit matters
        db.add(org)
        await db.commit()

    real_queue = adsconv.queue
    state = {"queued_paid": False, "failed": False}

    async def tracking_queue(db, org, action, **kw):
        result = await real_queue(db, org, action, **kw)
        if action == adsconv.ACTION_PAID:
            state["queued_paid"] = True
        return result

    monkeypatch.setattr(billing.adsconv, "queue", tracking_queue)

    real_commit = SAAsyncSession.commit

    async def flaky_commit(self):
        if state["queued_paid"] and not state["failed"]:
            state["failed"] = True  # exactly once: the ad-conversion commit in _credit's try block
            raise RuntimeError("simulated serialization failure")
        return await real_commit(self)

    monkeypatch.setattr(SAAsyncSession, "commit", flaky_commit)

    event = _pi_event(org_id, pi="pi_adsconv_commit_blip", cents=1000)
    r = await _deliver(c, event)
    assert r.status_code == 200, r.text  # NOT a 500 — Stripe must not be told to retry this
    assert r.json()["credited"] is True
    assert state["failed"], "the flaky commit was never reached, or the request stopped early"

    body = (await c.get(f"/orgs/{org_id}/balance", headers=_h(owner))).json()
    # The payment is credited regardless of the ad-conversion commit's fate.
    assert body["balance_micro"] == get_settings().promo_grant_micro + 10_000_000

    async with session_maker() as db:
        # The default payment method save runs AFTER the failed ads-conversion commit; it only
        # succeeds if the session was rolled back and made usable again.
        fresh_org = await db.get(Org, org_id)
        assert fresh_org.stripe_default_pm == "pm_card_visa"


# ---- the SDK-boundary shape --------------------------------------------------------------------
# stripe-python's objects stopped subclassing dict, so `.get()` on one raises "'get' is a dict
# method, but a PaymentIntent is not a dict". Every consumer of `_sdk` reads dict-style, and the
# fakes in this suite return plain dicts through the same funnel — which is exactly how production
# 500'd on every `checkout.session.completed` while the suite stayed green. These tests run the
# REAL `_sdk`, feeding it genuine `StripeObject`s, to pin the conversion at the boundary.

async def test_sdk_converts_stripe_objects_to_plain_dicts(monkeypatch):
    monkeypatch.setattr(get_settings(), "stripe_secret_key", "sk_test_suite", raising=False)

    def fake_retrieve(api_key=None, **kw):
        return stripe.PaymentIntent.construct_from(
            {"id": "pi_shape", "payment_method": {"id": "pm_shape", "card": {"fingerprint": "fp_shape"}}},
            api_key)

    out = await billing._sdk(fake_retrieve)
    assert type(out) is dict
    # Deep, not shallow: the nested object and its nested object are both plain dicts too.
    assert out.get("payment_method", {}).get("card", {}).get("fingerprint") == "fp_shape"

    def fake_list(api_key=None, **kw):
        return stripe.ListObject.construct_from(
            {"object": "list", "has_more": False,
             "data": [{"id": "ch_shape", "invoice": {"id": "in_shape"}}]},
            api_key)

    charges = await billing._sdk(fake_list)
    assert type(charges) is dict
    assert type(charges.get("data")[0]) is dict
    assert charges["data"][0].get("invoice", {}).get("id") == "in_shape"


async def test_pm_and_fingerprint_survives_sdk_objects(monkeypatch):
    """The exact production crash: `_pm_and_fingerprint` on the checkout-completed path, with the
    SDK function itself (not `_sdk`) faked, so the real funnel handles the real object shape."""
    monkeypatch.setattr(get_settings(), "stripe_secret_key", "sk_test_suite", raising=False)

    def fake_retrieve(api_key=None, id=None, expand=None):
        return stripe.PaymentIntent.construct_from(
            {"id": id, "payment_method": {"id": "pm_real", "card": {"fingerprint": "fp_real"}}},
            api_key)

    monkeypatch.setattr(stripe.PaymentIntent, "retrieve", staticmethod(fake_retrieve))
    pm_id, fingerprint = await billing._pm_and_fingerprint("pi_real")
    assert (pm_id, fingerprint) == ("pm_real", "fp_real")


# ---- tiered bonus + the ladder default ---------------------------------------------------------
@pytest.mark.parametrize("usd,bonus,pct", [
    (49, 0, 0), (50, 2_500_000, 5), (99, 4_950_000, 5), (250, 37_500_000, 15),
])
def test_bonus_tiers_apply_the_highest_floor_at_or_below_the_amount(usd, bonus, pct):
    assert billing.bonus_for_topup(usd * 1_000_000) == (bonus, pct)


@pytest.mark.parametrize("amount", [1, 5, 0.5, 2.5, 99_999, "x"])
def test_threshold_validation_is_not_the_topup_minimum(amount):
    """A $5 threshold is fine even though a $5 top-up is not: the threshold is not a charge."""
    if amount in (1, 5):
        assert billing.validate_threshold_usd(amount) == amount
    else:
        with pytest.raises(billing.TopupRejected):
            billing.validate_threshold_usd(amount)


async def test_every_topup_grants_a_bonus_block_once_manual_or_auto(c: AsyncClient, monkeypatch):
    """$100 by hand → $100 purchased + $10 bonus, and a redelivery adds nothing. The bonus is its own
    promotional-rank block: the purchased (refundable) block stays exactly what the card paid."""
    org_id, owner = await _org(c)
    monkeypatch.setattr(billing, "_sdk", _no_sdk)
    promo = get_settings().promo_grant_micro
    event = _pi_event(org_id, pi="pi_bonus", cents=10_000)
    assert (await _deliver(c, event)).json()["credited"] is True
    assert (await _deliver(c, event)).json()["credited"] is False
    body = (await c.get(f"/orgs/{org_id}/balance", headers=_h(owner))).json()
    assert body["balance_micro"] == promo + 100_000_000 + 10_000_000
    kinds = [b["kind"] for b in body["blocks"]]
    assert kinds.count("purchased") == 1 and kinds.count("bonus") == 1
    purchased = [b for b in body["blocks"] if b["kind"] == "purchased"][0]
    assert purchased["amount_micro"] == 100_000_000
    grants = [e for e in body["entries"]["items"] if e["kind"] == "grant" and e["meta"].get("source") == "topup_bonus"]
    assert len(grants) == 1 and grants[0]["meta"]["payment_intent"] == "pi_bonus" and grants[0]["meta"]["pct"] == 10

    # An automatic refill of the same size earns the same bonus.
    r = await _deliver(c, _pi_event(org_id, pi="pi_bonus_auto", cents=10_000, auto="1"))
    assert r.json()["credited"] is True
    body = (await c.get(f"/orgs/{org_id}/balance", headers=_h(owner))).json()
    assert [b["kind"] for b in body["blocks"]].count("bonus") == 2
    assert body["balance_micro"] == promo + 220_000_000


async def test_inline_auto_charge_grants_the_bonus_once_and_the_webhook_adds_none(
        c: AsyncClient, monkeypatch):
    """The inline credit grants the bonus; the webhook for the same payment finds it and grants none."""
    org_id, owner = await _org(c)
    await _armed(org_id, autotopup_amount_micro=100_000_000, autotopup_monthly_cap_micro=500_000_000)
    monkeypatch.setattr(billing, "_sdk", _invoice_sdk("pi_auto_bonus", cents=10_000))
    assert (await _attempt(org_id))["ok"] is True
    monkeypatch.setattr(billing, "_sdk", _no_sdk)
    event = _pi_event(org_id, pi="pi_auto_bonus", cents=10_000, auto="1")
    assert (await _deliver(c, event)).json()["credited"] is False
    async with session_maker() as db:
        block_id = (await ledger.block_for_payment(db, "pi_auto_bonus")).id
        assert await billing._grant_topup_bonus(
            db, org_id, "pi_auto_bonus", block_id, 100_000_000) == (0, 0)
    body = (await c.get(f"/orgs/{org_id}/balance", headers=_h(owner))).json()
    bonus = [b for b in body["blocks"] if b["kind"] == "bonus"]
    assert len(bonus) == 1 and bonus[0]["amount_micro"] == 10_000_000
    assert body["balance_micro"] == 100 + 100_000_000 + 10_000_000


async def test_a_failed_inline_auto_bonus_is_granted_by_the_webhook(c: AsyncClient, monkeypatch):
    """The inline credit stays paid when its bonus grant fails; the webhook's delivery grants it."""
    org_id, owner = await _org(c)
    await _armed(org_id, autotopup_amount_micro=100_000_000, autotopup_monthly_cap_micro=500_000_000)
    monkeypatch.setattr(billing, "_sdk", _invoice_sdk("pi_auto_heal", cents=10_000))
    real = ledger.grant

    async def failing(db, oid, **kw):
        if kw.get("kind") == "bonus":
            raise RuntimeError("bonus grant down")
        return await real(db, oid, **kw)

    monkeypatch.setattr(ledger, "grant", failing)
    assert (await _attempt(org_id))["ok"] is True
    body = (await c.get(f"/orgs/{org_id}/balance", headers=_h(owner))).json()
    assert [b["kind"] for b in body["blocks"]].count("bonus") == 0
    monkeypatch.setattr(ledger, "grant", real)
    monkeypatch.setattr(billing, "_sdk", _no_sdk)
    event = _pi_event(org_id, pi="pi_auto_heal", cents=10_000, auto="1")
    assert (await _deliver(c, event)).json()["credited"] is False
    body = (await c.get(f"/orgs/{org_id}/balance", headers=_h(owner))).json()
    bonus = [b for b in body["blocks"] if b["kind"] == "bonus"]
    assert len(bonus) == 1 and bonus[0]["amount_micro"] == 10_000_000


async def test_bonus_burns_before_purchased_credit(c: AsyncClient, monkeypatch):
    org_id, owner = await _org(c)
    monkeypatch.setattr(billing, "_sdk", _no_sdk)
    await _deliver(c, _pi_event(org_id, pi="pi_burn", cents=5_000))  # $50 + $2.50 bonus
    spend = get_settings().promo_grant_micro + 1_000_000  # the whole promo grant plus $1 of bonus
    async with session_maker() as db:
        call_id = await ledger.reserve(db, org_id, "ep_burn", spend)
        await ledger.settle(db, call_id, spend)
    body = (await c.get(f"/orgs/{org_id}/balance", headers=_h(owner))).json()
    by_kind = {b["kind"]: b for b in body["blocks"]}
    assert by_kind["purchased"]["remaining_micro"] == 50_000_000, "purchased credit was touched first"
    assert by_kind["bonus"]["remaining_micro"] == 1_500_000


async def test_the_next_default_steps_one_preset_up_and_caps_at_fifty(c: AsyncClient, monkeypatch):
    org_id, owner = await _org(c)
    monkeypatch.setattr(billing, "_sdk", _no_sdk)
    state = lambda: c.get("/billing", headers=_h(owner))  # noqa: E731
    assert (await state()).json()["topup"]["default_usd"] == 10
    await _deliver(c, _pi_event(org_id, pi="pi_l1", cents=1_000))            # $10 → next is $50
    assert (await state()).json()["topup"]["default_usd"] == 50
    await _deliver(c, _pi_event(org_id, pi="pi_l2", cents=20_000, auto="1"))  # auto refills don't count
    assert (await state()).json()["topup"]["default_usd"] == 50
    await _deliver(c, _pi_event(org_id, pi="pi_l3", cents=5_000))            # $50 → would be $100, capped
    assert (await state()).json()["topup"]["default_usd"] == 50
    await _deliver(c, _pi_event(org_id, pi="pi_l4", cents=20_000))           # $200 → stays at the cap
    assert (await state()).json()["topup"]["default_usd"] == 50


async def test_topup_without_an_amount_uses_the_ladder_default(c: AsyncClient, monkeypatch):
    org_id, owner = await _org(c)
    monkeypatch.setattr(billing, "_sdk", _no_sdk)
    await _deliver(c, _pi_event(org_id, pi="pi_ld", cents=1_000))
    seen = {}

    async def fake_sdk(fn, /, **kw):
        if "Customer" in str(fn):
            return {"id": "cus_ld"}
        seen.update(kw)
        return {"id": "cs_ld", "url": "https://checkout.stripe.com/c/pay/cs_ld"}

    monkeypatch.setattr(billing, "_sdk", fake_sdk)
    r = await c.post("/billing/topup", json={}, headers=_h(owner))
    assert r.status_code == 200, r.text
    assert r.json()["amount_usd"] == 50


async def test_a_monthly_cap_below_one_refill_is_refused_and_0_removes_the_cap(c: AsyncClient, monkeypatch):
    org_id, owner = await _org(c)
    monkeypatch.setattr(billing, "_sdk", _no_sdk)
    base = {"enabled": True, "consent": True, "threshold_usd": 5, "amount_usd": 100, "setup_url": False}
    r = await c.post("/billing/autotopup", headers=_h(owner), json={**base, "monthly_cap_usd": 50})
    assert r.status_code == 422 and "below one refill" in r.text, r.text
    r = await c.post("/billing/autotopup", headers=_h(owner), json={**base, "monthly_cap_usd": 300})
    assert r.json()["autotopup"]["monthly_cap_usd"] == 300
    r = await c.post("/billing/autotopup", headers=_h(owner), json={**base, "monthly_cap_usd": 0})
    assert r.status_code == 200 and r.json()["autotopup"]["monthly_cap_usd"] == 0


async def test_a_topup_checkout_arms_a_consented_policy_that_was_waiting_for_a_card(c: AsyncClient, monkeypatch):
    """The modal flow: consent is stored first (no card → `no_card`), then the top-up Checkout saves
    the card. The PAYMENT webhook must arm the policy — there is no setup_intent in this flow."""
    org_id, owner = await _org(c)
    monkeypatch.setattr(billing, "_sdk", _no_sdk)
    r = await c.post("/billing/autotopup", headers=_h(owner),
                     json={"enabled": True, "consent": True, "threshold_usd": 5, "amount_usd": 100,
                           "monthly_cap_usd": 2000, "setup_url": False})
    assert r.status_code == 200, r.text
    assert r.json()["autotopup"]["enabled"] is False
    assert r.json()["autotopup"]["disabled_reason"] == "no_card" and "setup_url" not in r.json()

    async def pm(pi_id):
        return "pm_saved_by_checkout", "fp_1"
    monkeypatch.setattr(billing, "_pm_and_fingerprint", pm)
    session_event = {"id": "evt_cs_arm", "type": "checkout.session.completed", "data": {"object": {
        "id": "cs_arm", "object": "checkout.session", "mode": "payment", "payment_status": "paid",
        "amount_total": 10_000, "currency": "usd", "payment_intent": "pi_arm",
        "metadata": {"treg_org_id": str(org_id), "treg_kind": "topup"}}}}
    assert (await _deliver(c, session_event)).json()["credited"] is True
    body = (await c.get("/billing", headers=_h(owner))).json()
    assert body["card_on_file"] is True
    assert body["autotopup"]["enabled"] is True and body["autotopup"]["disabled_reason"] is None
    assert body["autotopup"]["amount_usd"] == 100 and body["autotopup"]["monthly_cap_usd"] == 2000
    # A redelivery (same card, already armed) is a no-op, and a deliberate OFF is not re-armed by it.
    await c.post("/billing/autotopup", json={"enabled": False, "consent": False}, headers=_h(owner))
    await _deliver(c, session_event)
    assert (await c.get("/billing", headers=_h(owner))).json()["autotopup"]["enabled"] is False


@pytest.mark.parametrize("first", ["checkout", "payment_intent"])
async def test_arena_checkout_attribution_survives_either_webhook_and_is_durable(c, monkeypatch, first):
    from treg import analytics
    from treg.models import LedgerEntry
    org_id, owner = await _org(c)
    sdk_calls, events = [], []
    async def sdk(fn, /, **kw):
        sdk_calls.append((str(fn), kw))
        if "Customer" in str(fn):
            return {"id": "cus_tracking"}
        if "Session" in str(fn):
            return {"id": "cs_tracking", "url": "https://checkout.stripe.com/test"}
        return {}
    monkeypatch.setattr(billing, "_sdk", sdk)
    monkeypatch.setattr(analytics, "capture", lambda *a, **k: events.append((a, k)))
    c.cookies.set("treg_entry_surface", "site")
    response = await c.post("/billing/topup", json={"amount_usd": 10, "checkout_source": "arena"}, headers=_h(owner))
    assert response.status_code == 200, response.text
    kw = next(kw for fn, kw in sdk_calls if "Session" in fn)
    for metadata in (kw["metadata"], kw["payment_intent_data"]["metadata"]):
        assert metadata["entry_surface"] == "site"
        assert metadata["checkout_source"] == "arena"
    pi = _pi_event(org_id, pi="pi_tracking", cents=1000, metadata=kw["payment_intent_data"]["metadata"])
    checkout = {"id": "evt_tracking", "type": "checkout.session.completed", "data": {"object": {
        "mode": "payment", "payment_status": "paid", "payment_intent": "pi_tracking", "amount_total": 1000,
        "metadata": kw["metadata"],
    }}}
    pair = [checkout, pi] if first == "checkout" else [pi, checkout]
    for event in pair + pair:
        assert (await _deliver(c, event)).status_code == 200
    started = [a for a, k in events if a[1] == "topup_started"]
    completed = [(a, k) for a, k in events if a[1] == "topup_completed"]
    assert len(started) == len(completed) == 1
    for props in (started[0][2], completed[0][0][2]):
        assert props["entry_surface"] == "site" and props["checkout_source"] == "arena"
    assert completed[0][1]["groups"]["team"] == completed[0][0][2]["org"]
    async with session_maker() as db:
        entries = (await db.execute(select(LedgerEntry).where(LedgerEntry.org_id == org_id, LedgerEntry.kind == "topup"))).scalars().all()
        assert len(entries) == 1
        assert entries[0].meta["entry_surface"] == "site"
        assert entries[0].meta["checkout_source"] == "arena"


def test_funnel_attribution_never_accepts_arbitrary_urls_or_payloads():
    from treg.analytics import funnel_surface
    for value in [None, {}, [], "https://example.test/?email=secret", "person@example.test", "arena\nsecret"]:
        assert funnel_surface(value) == "unknown"
    assert funnel_surface("arena") == "arena"


# ---- re-arming after repeated declines -----------------------------------------------------------
def _declined(**over) -> dict:
    """An org whose auto-top-up turned itself off after repeated declines on `pm_old`."""
    return {"autotopup_consented_at": datetime.now(timezone.utc).replace(tzinfo=None),
            "autotopup_enabled": False, "autotopup_disabled_reason": "max_attempts:card_declined",
            "autotopup_failures": 3, "stripe_customer_id": "cus_1", "stripe_default_pm": "pm_old", **over}


async def _paid_checkout(c: AsyncClient, monkeypatch, org_id: int, card: str, n: int = 1):
    async def pm(pi_id):
        return card, "fp_" + card
    monkeypatch.setattr(billing, "_pm_and_fingerprint", pm)
    return await _deliver(c, {"id": f"evt_cs_rearm_{n}", "type": "checkout.session.completed", "data": {
        "object": {"id": f"cs_rearm_{n}", "object": "checkout.session", "mode": "payment",
                   "payment_status": "paid", "amount_total": 2_000, "currency": "usd",
                   "payment_intent": f"pi_rearm_{n}",
                   "metadata": {"treg_org_id": str(org_id), "treg_kind": "topup"}}}})


async def _setup(c: AsyncClient, org_id: int, card: str, n: int = 1):
    return await _deliver(c, {"id": f"evt_si_rearm_{n}", "type": "setup_intent.succeeded", "data": {
        "object": {"id": f"seti_rearm_{n}", "object": "setup_intent", "payment_method": card,
                   "metadata": {"treg_org_id": str(org_id), "treg_kind": "autotopup_card"}}}})


@pytest.mark.parametrize("card", ["pm_old", "pm_new"])
async def test_a_manual_payment_re_arms_autotopup_after_declines(c: AsyncClient, monkeypatch, card):
    """Repeated declines turned it off, then the team paid by hand and it stayed off. A card that
    just paid is proof it works, the declined one included."""
    org_id, owner = await _org(c)
    monkeypatch.setattr(billing, "_sdk", _card_sync_only)
    await _set_org(org_id, **_declined())
    paid = await _paid_checkout(c, monkeypatch, org_id, card)
    assert paid.status_code == 200 and paid.json()["credited"] is True
    state = (await c.get("/billing", headers=_h(owner))).json()["autotopup"]
    assert state["enabled"] is True and state["disabled_reason"] is None
    async with session_maker() as db:
        org = await db.get(Org, org_id)
    assert org.autotopup_failures == 0 and org.stripe_default_pm == card


async def test_a_new_saved_card_re_arms_but_the_declined_card_saved_again_does_not(c: AsyncClient, monkeypatch):
    org_id, owner = await _org(c)
    monkeypatch.setattr(billing, "_sdk", _card_sync_only)
    await _set_org(org_id, **_declined())
    assert (await _setup(c, org_id, "pm_old", 1)).status_code == 200   # the same declined card: no proof
    assert (await c.get("/billing", headers=_h(owner))).json()["autotopup"]["enabled"] is False
    assert (await _setup(c, org_id, "pm_new", 2)).status_code == 200   # a different card: the cause is gone
    state = (await c.get("/billing", headers=_h(owner))).json()["autotopup"]
    assert state["enabled"] is True and state["disabled_reason"] is None


@pytest.mark.parametrize("reason, enabled", [("authentication_required", True), (None, False)])
async def test_manual_payment_recovers_3ds_but_not_a_deliberate_off(c: AsyncClient, monkeypatch,
                                                                    reason, enabled):
    org_id, owner = await _org(c)
    monkeypatch.setattr(billing, "_sdk", _card_sync_only)
    await _set_org(org_id, **_declined(autotopup_disabled_reason=reason))
    assert (await _paid_checkout(c, monkeypatch, org_id, "pm_new")).status_code == 200
    state = (await c.get("/billing", headers=_h(owner))).json()["autotopup"]
    assert state["enabled"] is enabled
    assert state["disabled_reason"] == (None if enabled else reason)


# ---- charges per hour -----------------------------------------------------------------------------
@pytest.mark.parametrize("minutes_ago, failures, per_hour, fires", [
    (13, 0, 0, True),      # default 5 an hour: 12 minutes after a success is enough
    (11, 0, 0, False),
    (13, 1, 0, False),     # after a FAILED charge the wait is still one hour
    (61, 1, 0, True),
    (2, 0, 60, True),      # the team's own setting: 60 an hour = one a minute
])
async def test_charges_per_hour_sets_the_wait_after_a_success(c: AsyncClient, monkeypatch,
                                                              minutes_ago, failures, per_hour, fires):
    org_id, _ = await _org(c)
    await _armed(org_id, autotopup_failures=failures, autotopup_max_per_hour=per_hour,
                 autotopup_last_attempt_at=billing._now() - timedelta(minutes=minutes_ago))
    monkeypatch.setattr(billing, "configured", lambda: True)

    async def fake_run(oid, **_):
        billing._scheduled.discard(oid)
    monkeypatch.setattr(billing, "_run_autotopup", fake_run)
    async with session_maker() as db:
        org = await db.get(Org, org_id)
        assert billing.maybe_schedule_autotopup(org) is fires
    if not fires:                                        # the DB check under the lock agrees
        assert (await _attempt(org_id))["reason"] == "cooldown"


async def test_a_team_sets_its_charges_per_hour(c: AsyncClient, monkeypatch):
    org_id, owner = await _org(c)
    monkeypatch.setattr(billing, "_sdk", _no_sdk)
    await _set_org(org_id, autotopup_consented_at=billing._now())
    r = await c.post("/billing/autotopup", headers=_h(owner),
                     json={"enabled": True, "consent": True, "per_hour": 10, "setup_url": False})
    assert r.status_code == 200, r.text
    state = r.json()["autotopup"]
    assert state["per_hour"] == 10 and state["wait_s"] == 360
    for bad in (0, 61):
        r = await c.post("/billing/autotopup", headers=_h(owner), json={"enabled": True, "per_hour": bad})
        assert r.status_code in (400, 422), r.text
    assert (await c.get("/billing", headers=_h(owner))).json()["autotopup"]["per_hour"] == 10


# ---- refunds revoke the refunded payment's unspent credit ----------------------------------------
def _refund_event(pi: str, refunded_cents: int, *, evt: str = "evt_refund") -> dict:
    return {"id": evt, "type": "charge.refunded", "data": {"object": {
        "id": f"ch_{pi}", "object": "charge", "payment_intent": pi,
        "amount_refunded": refunded_cents, "refunded": True}}}


async def _purchased(org_id: int) -> dict[str, int]:
    async with session_maker() as db:
        return {b.stripe_payment_intent: b.remaining_micro for b in await ledger.blocks_of(db, org_id)
                if b.kind == "purchased"}


async def _revoke_entries(org_id: int) -> list:
    async with session_maker() as db:
        return [e for e in await ledger.entries_of(db, org_id, limit=200) if e.kind == "revoke"]


async def test_a_refund_revokes_only_that_payments_credit_and_stops_auto_topup(c: AsyncClient, monkeypatch):
    """$10 by hand, then a $20 refill the team did not want. Refunding the $20 in Stripe takes back
    exactly that block; the $10 stays, and auto top-up goes off so the card is not charged again."""
    org_id, owner = await _org(c)
    monkeypatch.setattr(billing, "_sdk", _no_sdk)
    await _deliver(c, _pi_event(org_id, pi="pi_keep", cents=1_000))
    await _deliver(c, _pi_event(org_id, pi="pi_extra", cents=2_000, auto="1"))
    await _set_org(org_id, autotopup_enabled=True, autotopup_consented_at=datetime.now(timezone.utc).replace(tzinfo=None),
                   stripe_default_pm="pm_card_visa")
    async with session_maker() as db:
        before = await ledger.balance_of(db, org_id)
    assert (await callers.member(owner, "")).org.autotopup_enabled is True

    r = await _deliver(c, _refund_event("pi_extra", 2_000))
    assert r.status_code == 200, r.text
    assert r.json()["revoked_micro"] == 20_000_000 and r.json()["shortfall_micro"] == 0
    assert (await callers.member(owner, "")).org.autotopup_enabled is False, "the call road forgot it"
    async with session_maker() as db:
        assert await ledger.balance_of(db, org_id) == before - 20_000_000
        org = await db.get(Org, org_id)
        assert org.autotopup_enabled is False and org.autotopup_disabled_reason == "payment_refunded"
    assert await _purchased(org_id) == {"pi_keep": 10_000_000, "pi_extra": 0}

    # Redelivery takes nothing and writes nothing.
    assert (await _deliver(c, _refund_event("pi_extra", 2_000))).json()["recorded"] is False
    assert len(await _revoke_entries(org_id)) == 1

    history = (await c.get("/billing/history", headers=_h(owner))).json()["items"]
    refunded = {i["payment_intent"]: i["refunded_micro"] for i in history}
    assert refunded == {"pi_keep": 0, "pi_extra": 20_000_000}


async def test_partial_refunds_accumulate_and_take_the_bonus_in_proportion(c: AsyncClient, monkeypatch):
    org_id, _ = await _org(c)
    monkeypatch.setattr(billing, "_sdk", _no_sdk)
    await _deliver(c, _pi_event(org_id, pi="pi_part", cents=10_000))  # $100 + $10 bonus
    async with session_maker() as db:
        before = await ledger.balance_of(db, org_id)

    await _deliver(c, _refund_event("pi_part", 2_500, evt="evt_r1"))
    await _deliver(c, _refund_event("pi_part", 4_000, evt="evt_r2"))
    # A late copy of the first refund's event is older than what is already recorded.
    assert (await _deliver(c, _refund_event("pi_part", 2_500, evt="evt_r1"))).json()["recorded"] is False

    async with session_maker() as db:
        assert await ledger.balance_of(db, org_id) == before - 40_000_000 - 4_000_000
        bonus = [b for b in await ledger.blocks_of(db, org_id) if b.kind == "bonus"][0]
        assert bonus.remaining_micro == 6_000_000
    assert (await _purchased(org_id))["pi_part"] == 60_000_000


async def test_the_operator_rerun_takes_held_credit_without_switching_auto_topup_off_again(
        c: AsyncClient, monkeypatch):
    """Credit held by a call in flight is not taken, and the balance never goes below zero; the
    operator's re-run takes it once the call lets go. Auto top-up goes off for a refund not seen
    before; collecting the rest of that same refund must not undo an owner who switched it back on."""
    org_id, _ = await _org(c)
    monkeypatch.setattr(billing, "_sdk", _no_sdk)
    await _deliver(c, _pi_event(org_id, pi="pi_rerun", cents=2_000))
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    await _set_org(org_id, autotopup_enabled=True, autotopup_consented_at=now, stripe_default_pm="pm_card_visa")
    async with session_maker() as db:
        held = await ledger.reserve(db, org_id, "ep_held", get_settings().promo_grant_micro + 4_000_000)
    r = (await _deliver(c, _refund_event("pi_rerun", 2_000))).json()
    assert r["revoked_micro"] == 16_000_000 and r["held_micro"] == 4_000_000
    async with session_maker() as db:
        assert await ledger.balance_of(db, org_id) == 0
        assert (await db.get(Org, org_id)).autotopup_disabled_reason == "payment_refunded"
        await ledger.release(db, held)
    await _set_org(org_id, autotopup_enabled=True, autotopup_disabled_reason=None)

    async def stripe(fn, /, **kw):
        assert fn == billing.stripe_adapter.PAYMENT_INTENT_RETRIEVE and kw["id"] == "pi_rerun"
        return {"id": "pi_rerun", "latest_charge": {"id": "ch_pi_rerun", "amount_refunded": 2_000}}

    monkeypatch.setattr(billing, "_sdk", stripe)
    r = await billing.revoke_refunded_payment("pi_rerun")
    assert r["revoked_micro"] == 4_000_000 and r["held_micro"] == 0 and r["autotopup_stopped"] is False
    async with session_maker() as db:
        assert (await db.get(Org, org_id)).autotopup_enabled is True
    assert await _purchased(org_id) == {"pi_rerun": 0}


async def test_a_refund_of_fully_spent_credit_is_still_recorded(c: AsyncClient, monkeypatch):
    org_id, owner = await _org(c)
    monkeypatch.setattr(billing, "_sdk", _no_sdk)
    promo = get_settings().promo_grant_micro
    await _deliver(c, _pi_event(org_id, pi="pi_gone", cents=1_000))
    async with session_maker() as db:
        call = await ledger.reserve(db, org_id, "ep_all", promo + 10_000_000)
        await ledger.settle(db, call, promo + 10_000_000)
    r = (await _deliver(c, _refund_event("pi_gone", 1_000))).json()
    assert r["recorded"] is True and r["revoked_micro"] == 0 and r["shortfall_micro"] == 10_000_000
    assert r["held_micro"] == 0
    history = (await c.get("/billing/history", headers=_h(owner))).json()["items"]
    assert history[0]["refunded_micro"] == 10_000_000


# ---- operator: adopt a newer portal card treg missed --------------------------------------------
def _card_sync_sdk(default: str | None, cards: dict):
    async def sdk(fn, /, **kw):
        if fn == billing.stripe_adapter.CUSTOMER_RETRIEVE:
            return {"id": kw["id"], "invoice_settings": {"default_payment_method": default}}
        if fn == billing.stripe_adapter.PAYMENT_METHOD_RETRIEVE:
            if kw["id"] not in cards:
                raise stripe.InvalidRequestError("No such PaymentMethod", param="id",
                                                 code="resource_missing", http_status=404)
            return {"id": kw["id"], **cards[kw["id"]]}
        raise AssertionError(f"card-sync must only read Stripe: {fn}")
    return sdk


def _pm(created: int, fingerprint: str, customer: str | None = "cus_armed") -> dict:
    return {"created": created, "customer": customer, "card": {"fingerprint": fingerprint}}


async def test_card_sync_adopts_a_newer_portal_card_only_with_apply(c: AsyncClient, monkeypatch):
    org_id, owner = await _org(c)
    await _armed(org_id, autotopup_enabled=False, autotopup_disabled_reason="no_card")
    monkeypatch.setattr(billing, "_sdk", _card_sync_sdk(
        "pm_portal", {"pm_armed": _pm(100, "fp_old", None), "pm_portal": _pm(200, "fp_new")}))
    report = await billing.sync_card_from_stripe(org_id)
    assert report["action"] == "adopt" and report["applied"] is False
    assert report["stored_attached"] is False and await _stored_pm(org_id) == "pm_armed"
    applied = await billing.sync_card_from_stripe(org_id, apply=True)
    assert applied["applied"] is True and applied["changed"] is True
    assert await _stored_pm(org_id) == "pm_portal"
    state = (await c.get("/billing", headers=_h(owner))).json()["autotopup"]
    assert state["enabled"] is True and state["disabled_reason"] is None
    # A second run finds nothing left to do.
    assert (await billing.sync_card_from_stripe(org_id, apply=True))["reason"] == \
        "already the stored card"


@pytest.mark.parametrize("default, cards, reason", [
    (None, {}, "no Stripe default card"),
    ("pm_portal", {"pm_armed": _pm(100, "fp_a"), "pm_portal": _pm(200, "fp_a")},
     "same physical card"),
    ("pm_portal", {"pm_armed": _pm(300, "fp_a"), "pm_portal": _pm(200, "fp_b")},
     "stored card is the newer choice"),
    ("pm_portal", {"pm_armed": _pm(100, "fp_a"), "pm_portal": _pm(200, "fp_b", None)},
     "Stripe default is not attached"),
    ("pm_portal", {"pm_portal": _pm(200, "fp_b")}, "stored card is gone; check by hand"),
], ids=["no_default", "same_card", "stored_newer", "default_detached", "stored_gone"])
async def test_card_sync_leaves_the_stored_card_when_it_is_not_clearly_older(
        c: AsyncClient, monkeypatch, default, cards, reason):
    org_id, _ = await _org(c)
    await _armed(org_id)
    monkeypatch.setattr(billing, "_sdk", _card_sync_sdk(default, cards))
    result = await billing.sync_card_from_stripe(org_id, apply=True)
    assert result["action"] == "none" and result["reason"] == reason
    assert await _stored_pm(org_id) == "pm_armed"


async def test_card_sync_does_not_overwrite_a_card_saved_while_it_checked(c: AsyncClient,
                                                                          monkeypatch):
    org_id, _ = await _org(c)
    await _armed(org_id)
    reads = _card_sync_sdk("pm_portal", {"pm_armed": _pm(100, "fp_a"),
                                         "pm_portal": _pm(200, "fp_b")})

    async def sdk(fn, /, **kw):
        result = await reads(fn, **kw)
        if fn == billing.stripe_adapter.CUSTOMER_RETRIEVE:
            await _set_org(org_id, stripe_default_pm="pm_saved_meanwhile")
        return result

    monkeypatch.setattr(billing, "_sdk", sdk)
    result = await billing.sync_card_from_stripe(org_id, apply=True)
    assert result["reason"] == "stored card changed since the check"
    assert await _stored_pm(org_id) == "pm_saved_meanwhile"


async def test_card_sync_write_is_conditioned_on_the_stored_card(c: AsyncClient, monkeypatch):
    """A card change committed after the check but before the write must win: the stored-card
    test is part of the UPDATE itself."""
    org_id, _ = await _org(c)
    await _armed(org_id)
    monkeypatch.setattr(billing, "_sdk", _card_sync_sdk(
        "pm_portal", {"pm_armed": _pm(100, "fp_a"), "pm_portal": _pm(200, "fp_b")}))
    real = billing._set_default_pm

    async def webhook_lands_first(db, *args, **kwargs):
        await _set_org(org_id, stripe_default_pm="pm_webhook")
        return await real(db, *args, **kwargs)

    monkeypatch.setattr(billing, "_set_default_pm", webhook_lands_first)
    result = await billing.sync_card_from_stripe(org_id, apply=True)
    assert result["reason"] == "stored card changed since the check"
    assert await _stored_pm(org_id) == "pm_webhook"


async def test_card_sync_worker_reports_each_team_and_fails_on_an_error(c: AsyncClient,
                                                                        monkeypatch, capsys):
    from treg import worker
    from treg.infra import db as treg_db
    org_id, _ = await _org(c)
    await _armed(org_id)

    async def no_check():
        return None

    monkeypatch.setattr(treg_db, "verify_db", no_check)

    async def sync(team, *, apply):
        if team != org_id:
            raise stripe.APIConnectionError("down")
        return {"org_id": team, "action": "none", "applied": apply}

    monkeypatch.setattr(billing, "sync_card_from_stripe", sync)
    args = argparse.Namespace(org=[org_id, org_id + 1], apply=False)
    assert await worker._admin_card_sync(args) == 1
    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines()
             if line.startswith("{")]
    assert lines == [{"action": "none", "applied": False, "org_id": org_id},
                     {"action": "error", "error": "APIConnectionError", "org_id": org_id + 1}]


async def test_a_top_up_receipt_is_sent_holding_no_db_connection(c: AsyncClient, monkeypatch,
                                                                 connections_held_here):
    org_id, _ = await _org(c)
    seen: list[int] = []

    async def receipt(*args, **kwargs):
        seen.append(connections_held_here())

    monkeypatch.setattr(billing, "_sdk", _no_sdk)
    monkeypatch.setattr(billing.email_mod, "send_topup_receipt", receipt)
    assert (await _deliver(c, _pi_event(org_id, pi="pi_receipt_pool"))).status_code == 200
    assert seen == [0]


async def test_the_billing_portal_calls_stripe_holding_no_db_connection(c: AsyncClient, monkeypatch,
                                                                        connections_held_here):
    org_id, owner = await _org(c)
    await _set_org(org_id, stripe_customer_id="cus_portal_pool")
    seen: list[int] = []

    async def fake_sdk(fn, /, **kw):
        seen.append(connections_held_here())
        return {"url": "https://billing.stripe.com/p/session/test_pool"}

    monkeypatch.setattr(billing, "_sdk", fake_sdk)
    assert (await c.post("/billing/portal", headers=_h(owner))).status_code == 200
    assert seen == [0]


async def test_auto_top_up_setup_calls_stripe_holding_no_db_connection(c: AsyncClient, monkeypatch,
                                                                       connections_held_here):
    org_id, owner = await _org(c)
    await _set_org(org_id, stripe_customer_id="cus_setup_pool")
    seen: list[int] = []

    async def fake_sdk(fn, /, **kw):
        seen.append(connections_held_here())
        return {"id": "cs_setup_pool", "url": "https://checkout.stripe.com/c/pay/cs_setup_pool"}

    monkeypatch.setattr(billing, "_sdk", fake_sdk)
    r = await c.post("/billing/autotopup",
                     json={"enabled": True, "consent": True, "threshold_usd": 5, "amount_usd": 25},
                     headers=_h(owner))
    assert r.status_code == 200, r.text
    assert r.json()["setup_url"].endswith("cs_setup_pool")
    assert seen == [0]


def test_stripe_requests_have_an_explicit_timeout():
    client = stripe.default_http_client
    assert client is not None and client._timeout == billing.stripe_adapter.TIMEOUT_S
