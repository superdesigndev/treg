"""Response models for the team SSO routes."""

from pydantic import BaseModel


class SSOPlan(BaseModel):
    id: str
    price_id: str
    usd_monthly_cents: int
    directory_sync: bool


class SSOStatus(BaseModel):
    configured: bool
    billing_configured: bool
    plan: str | None
    subscription_status: str | None
    sso_ready: bool
    directory_ready: bool
    enforced: bool
    cleanup_pending: bool
    cancel_at_period_end: bool
    plans: list[SSOPlan]


class SSODomain(BaseModel):
    domain: str
    state: str


class SSODomains(BaseModel):
    status: str
    domains: list[SSODomain]


class SSOBlockedMember(BaseModel):
    user_id: int
    email: str


class SSOBlockedMembers(BaseModel):
    members: list[SSOBlockedMember]


class SSORestored(BaseModel):
    restored: int


class SSOUrl(BaseModel):
    url: str


class SSOInvited(BaseModel):
    invited: bool


class SSOTeam(BaseModel):
    name: str
    slug: str


class SSODiscovered(BaseModel):
    teams: list[SSOTeam]


class SSOEnforced(BaseModel):
    enforced: bool


class SSOCancelScheduled(BaseModel):
    cancel_at_period_end: bool
