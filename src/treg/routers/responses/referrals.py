"""Response models for the referral routes."""

from pydantic import BaseModel


class ReferralCreditOrg(BaseModel):
    org_id: int
    name: str


class ReferralTerms(BaseModel):
    referrer_micro: int
    referred_micro: int
    min_topup_micro: int
    hold_days: int


class ReferralCap(BaseModel):
    paid: int
    limit: int | None
    standard_limit: int
    affiliate: bool


class ReferralTotals(BaseModel):
    signed_up: int
    topped_up: int
    earned_micro: int
    pending_micro: int


class ReferralItem(BaseModel):
    email: str
    status: str
    reason: str
    signed_up_at: str | None
    topped_up_at: str | None
    paid_at: str | None
    pays_at: str | None
    reward_micro: int


class ReferralSummary(BaseModel):
    code: str
    link: str
    credit_org: ReferralCreditOrg | None
    eligible: bool
    terms: ReferralTerms
    cap: ReferralCap
    totals: ReferralTotals
    referrals: list[ReferralItem]


class ReferralCode(BaseModel):
    code: str
    link: str
