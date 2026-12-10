"""Prepaid balance and Stripe billing (`/orgs/{org_id}/balance`, `/billing/*`). Amounts are integer
micro-USD; each `*_usd` twin is for display only."""

from __future__ import annotations

from typing import Annotated, Any

from pydantic import BaseModel, WithJsonSchema

# A JSON number kept as it was computed: an int stays an int and a float a float.
Number = Annotated[int | float, WithJsonSchema({"type": "number"})]


class CreditBlockView(BaseModel):
    id: str
    kind: str
    amount_micro: int
    remaining_micro: int
    remaining_usd: float
    currency: str
    expires_at: str | None
    created_at: str | None


class HoldView(BaseModel):
    call_id: str
    endpoint_id: str | None
    amount_micro: int
    created_at: str | None


class LedgerItem(BaseModel):
    id: str
    kind: str
    amount_micro: int
    amount_usd: float
    block_id: str | None
    call_id: str | None
    endpoint_id: str | None
    meta: dict[str, Any] | None
    created_at: str | None


class LedgerPage(BaseModel):
    """`withheld` is true when `items` is empty because the caller is below admin."""

    limit: int
    offset: int
    withheld: bool
    items: list[LedgerItem]


class Balance(BaseModel):
    """The team's balance. Credit blocks and ledger entries are admin+ only."""

    org_id: int
    balance_micro: int
    balance_usd: float
    promo_grant_micro: int
    signup_credit: str | None
    signup_credit_note: str | None = None
    user_notice: str | None = None
    blocks: list[CreditBlockView]
    holds: list[HoldView]
    entries: LedgerPage


class TopupOptions(BaseModel):
    min_usd: Number
    max_usd: Number
    default_usd: Number
    presets: list[Number]
    bonus_tiers: dict[int, int]


class AutoTopup(BaseModel):
    enabled: bool
    consented_at: str | None
    threshold_micro: int
    threshold_usd: float
    amount_micro: int
    amount_usd: float
    monthly_cap_micro: int
    monthly_cap_usd: float
    month_spend_micro: int
    month_spend_usd: float
    cap_reached: bool
    disabled_reason: str | None
    disabled_message: str | None
    failures: int
    last_attempt_at: str | None
    recovery_payment_intent: str | None
    cooldown_s: int
    per_hour: int
    wait_s: int
    max_attempts: int


class ReferralOffer(BaseModel):
    referred_micro: int
    referrer_micro: int
    min_topup_micro: int
    topped_up_micro: int
    remaining_micro: int
    hold_days: int
    referrer_masked: str


class BillingState(BaseModel):
    """Whether top-ups are available, the Stripe customer and card, and the auto-top-up policy.
    `setup_url` comes back when enabling auto top-up needs a card first."""

    org_id: int
    configured: bool
    balance_micro: int
    balance_usd: float
    customer: bool
    card_on_file: bool
    refused_banner_below_micro: int
    portal: bool
    topup: TopupOptions
    autotopup: AutoTopup
    referral_offer: ReferralOffer | None = None
    setup_url: str | None = None


class TopupCheckout(BaseModel):
    """A hosted Checkout to pay on. The balance moves only when Stripe confirms the payment."""

    url: str
    session_id: str
    amount_micro: int
    amount_usd: Number


class PaymentHistoryItem(BaseModel):
    """A top-up (`kind` manual or auto) or an SSO subscription invoice (`kind` subscription)."""

    id: str
    kind: str
    status: str
    amount_micro: int
    created_at: str | None
    invoice_pdf: str
    hosted_invoice_url: str
    receipt_url: str
    payment_intent: str | None = None
    amount_usd: float | None = None
    auto: bool | None = None
    bonus_micro: int | None = None
    invoice_number: str | None = None
    refunded_micro: int | None = None
    number: str | None = None
    currency: str | None = None


class PaymentHistory(BaseModel):
    items: list[PaymentHistoryItem]
    stripe_ok: bool
    subscription_invoices_ok: bool
    next_cursor: str | None


class PortalLink(BaseModel):
    url: str
