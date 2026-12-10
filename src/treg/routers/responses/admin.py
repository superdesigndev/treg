"""Response models for the superadmin routes in `routers/admin.py`."""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field


class StatsTotals(BaseModel):
    users: int
    orgs: int
    tools: int
    secrets: int
    bundles: int
    calls: int
    superadmins: int
    suspended_orgs: int


class StatsCalls(BaseModel):
    last_7d: int
    last_30d: int
    total: int
    success_rate: float | None


class StatsGrowth(BaseModel):
    new_users_7d: int
    new_users_30d: int
    new_orgs_7d: int
    new_orgs_30d: int


class AdminStats(BaseModel):
    totals: StatsTotals
    tools_by_injector: dict[str, int]
    tools_by_host: dict[str, int]
    credential_health: dict[str, int]
    calls: StatsCalls
    growth: StatsGrowth


class AdminOrgRow(BaseModel):
    id: int
    slug: str
    name: str
    suspended: bool
    members: int
    roles: dict[str, int]
    tools: int
    secrets: int
    bundles: int
    created_at: str


class OrgMember(BaseModel):
    user_id: int
    email: str | None
    role: str


class OrgTool(BaseModel):
    id: int
    name: str
    host: str
    owner: str
    injectors: list[str | None]


class OrgSecret(BaseModel):
    id: int
    name: str
    kind: str
    health: str
    owner: str


class OrgRecentCall(BaseModel):
    tool: str
    method: str
    status: int
    user: str
    at: str


class AdminOrgDetail(BaseModel):
    id: int
    slug: str
    name: str
    suspended: bool
    end_users_enabled: bool
    end_user_providers: list[str]
    members: list[OrgMember]
    tools: list[OrgTool]
    secrets: list[OrgSecret]
    recent_calls: list[OrgRecentCall]


class UserOrg(BaseModel):
    slug: str | None
    role: str


class AdminUserRow(BaseModel):
    id: int
    email: str
    is_superadmin: bool
    suspended: bool
    orgs: list[UserOrg]
    created_at: str


class AdminToolRow(BaseModel):
    id: int
    name: str
    org: str | None
    host: str
    owner: str
    injectors: list[str | None]


class ShareSide(BaseModel):
    total: int
    by_provider: dict[str, int]


class ShareTeams(BaseModel):
    total: int
    by_provider: dict[str, int]
    weighted: dict[str, float]
    direct: ShareSide
    routed: ShareSide


class ShareJob(BaseModel):
    capability: str
    requests: int
    answered: int
    by_provider: dict[str, int]
    teams: ShareTeams


class AdminShare(BaseModel):
    since: str
    minutes: int
    jobs: list[ShareJob]


class ShadowRow(BaseModel):
    capability: str
    served_endpoint: str
    pairs: int
    answered: int
    served_hit_pct: float | None
    shadow_hit_pct: float | None
    both_found: int
    shadow_hit_with_email_pct: float | None
    shadow_error_pct: float | None
    shadow_p50_ms: int | float | None
    shadow_p95_ms: int | None
    agreement_pct: dict[str, float | None]
    shadow_units_per_1k: float | None
    served_usd_per_1k: float | None


class AdminShadow(BaseModel):
    enabled: bool
    since: str
    days: int
    rows: list[ShadowRow]


class AdminCallRow(BaseModel):
    id: int
    org_id: int | None
    user: str
    tool: str
    method: str
    status: int
    at: str
    endpoint_id: str | None
    provider: str | None
    tier: str | None
    call_ref: str
    charged_micro: int | None
    observed_micro: int | None
    duration_ms: int | None
    upstream_ms: int | None
    cached: bool
    error_reason: str | None


class DailyJob(BaseModel):
    answered: int
    provider_answered: int


class DailyRow(BaseModel):
    day: str
    calls: int
    provider_calls: int
    jobs: dict[str, DailyJob]


class AdminDaily(BaseModel):
    provider: str
    days: list[DailyRow]


class AdminErrorRow(BaseModel):
    id: int
    call_ref: str
    at: str
    org: str | None
    endpoint_id: str | None
    provider: str | None
    tier: str | None
    status: int
    method: str
    refused_by: str | None
    duration_ms: int | None
    request: str | None
    response: str | None
    expired: bool


class AdminErrors(BaseModel):
    since: str
    days: int
    retention_days: int
    errors: list[AdminErrorRow]


class AdminHealthRow(BaseModel):
    secret_id: int
    name: str
    org: str | None
    kind: str
    status: str
    detail: str


class DriftRow(BaseModel):
    endpoint_id: str | None
    provider: str | None
    calls: int
    estimate_mean_micro: float
    estimate_max_micro: int
    observed_mean_micro: float
    observed_max_micro: int
    estimate_mean_usd: float
    observed_mean_usd: float
    drift_ratio: float | None
    drift_micro: float
    flagged: bool


class ReconcileDrift(BaseModel):
    since: str
    since_days: int
    min_calls: int
    tolerance: float
    flagged: list[DriftRow]
    endpoints: list[DriftRow]


class SpendProvider(BaseModel):
    provider: str
    calls: int
    reported_calls: int
    charged_micro: int
    provider_reported_micro: int
    orgs: int
    shortfall_micro: int
    charged_usd: float
    provider_reported_usd: float
    provider_cost_est_micro: int
    provider_cost_est_usd: float


class ReconcileSpend(BaseModel):
    since: str
    since_days: int
    margin: float
    providers: list[SpendProvider]
    calls: int
    charged_micro: int
    charged_usd: float


class RepeatProvider(BaseModel):
    provider: str
    calls: int
    distinct_params: int
    repeat_calls: int
    repeat_ratio: float
    cost_micro: int
    cost_usd: float


class RepeatedQuery(BaseModel):
    params_hash: str
    endpoint_id: str | None
    provider: str | None
    calls: int
    cost_micro: int
    cost_usd: float
    repeat_cost_micro: int


class ReconcileRepeats(BaseModel):
    since: str
    since_days: int
    calls: int
    repeat_calls: int
    repeat_ratio: float
    providers: list[RepeatProvider]
    top_repeated: list[RepeatedQuery]


class PendingAge(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    under_5m: int
    five_m_to_1h: int = Field(alias="5m_to_1h")
    one_h_to_6h: int = Field(alias="1h_to_6h")
    six_h_to_24h: int = Field(alias="6h_to_24h")
    over_24h: int


class AbsorbedTimeout(BaseModel):
    call_id: str
    org_id: int
    provider: str
    endpoint_id: str
    reserved_micro: int
    settled_micro: int | None
    completed_at: str


class TaskProvider(BaseModel):
    provider: str
    successes: int
    failures: int
    settled_micro: int
    tasks: int
    success_rate: float | None
    settled_usd: float


class Overrun(BaseModel):
    call_id: str
    org_id: int
    provider: str
    endpoint_id: str
    reserved_micro: int
    settled_micro: int
    overrun_micro: int
    ratio: float | None
    completed_at: str


class OverrunByEndpoint(BaseModel):
    endpoint_id: str
    provider: str
    tasks: int
    overrun_micro: int
    max_ratio: float


class Shortfall(BaseModel):
    call_id: str | None
    org_id: int
    endpoint_id: str | None
    settled_micro: int
    consumed_micro: int
    shortfall_micro: int
    created_at: str | None


class ReconcileAsyncTasks(BaseModel):
    since: str
    since_days: int
    pending: int
    pending_age: PendingAge
    absorbed_timeouts: list[AbsorbedTimeout]
    providers: list[TaskProvider]
    overruns: list[Overrun]
    overruns_by_endpoint: list[OverrunByEndpoint]
    absorbed_shortfalls: list[Shortfall]
    absorbed_shortfall_micro: int


class ArchiveEndpointRow(BaseModel):
    endpoint_id: str
    provider: str
    policy: str
    keys: int
    refetches: int
    stable: int
    changed: int
    change_ratio: float | None
    newest_fetch: str | None
    hits: int
    kept_bytes: int


class AdminArchive(BaseModel):
    mode: str
    change_outcomes: dict[str, int]
    body_outcomes: dict[str, int]
    comparison_mode: str
    ttl_policy: str
    serve_endpoints: list[str]
    serve_percent: int
    serve_max_age_s: dict[str, int]
    change_statistics_scope: str
    keys: int
    snapshots: int
    bodies_kept: int
    kept_bytes: int
    hits_today: int
    refreshes_today: int
    endpoints: list[ArchiveEndpointRow]


class ArchiveVersion(BaseModel):
    version: int
    origin: str
    size_bytes: int
    stored: str
    fetched_at: str


class ArchiveKeyRow(BaseModel):
    key_hash: str
    ttl_s: int
    policy: str
    stable: int
    changed: int
    fetched_at: str
    last_requested_at: str | None
    last_changed_at: str | None
    question: str
    versions: list[ArchiveVersion]


class ArchiveEvent(BaseModel):
    at: str
    cached: bool
    status: int
    charged_micro: int | None


class AdminArchiveKeys(BaseModel):
    endpoint_id: str
    keys: list[ArchiveKeyRow]
    events: list[ArchiveEvent]


class AdminArchiveBody(BaseModel):
    key_hash: str
    version: int
    origin: str
    fetched_at: str
    media_type: str
    size_bytes: int
    stored: bool
    body_storage: str | None
    carried_by_version: int | None
    body_text: str | None
    note: str | None


class ReferralRow(BaseModel):
    id: int
    code: str
    status: str
    reason: str
    referrer: str
    referred: str
    referred_org_id: int
    created_at: str | None
    qualified_at: str | None
    paid_at: str | None
    paid_micro: int


class AdminReferrals(BaseModel):
    counts: dict[str, int]
    paid_micro: int
    pending_payout_micro: int
    referrals: list[ReferralRow]


class AffiliateUser(BaseModel):
    id: int
    email: str
    suspended: bool
    referral_code: str | None


class AffiliateCap(BaseModel):
    paid: int
    limit: int | None
    standard_limit: int
    affiliate: bool


class AffiliateEvent(BaseModel):
    operation_id: str
    version: int
    previous_affiliate: bool
    affiliate: bool
    reason: str
    principal: str
    created_at: str


class AffiliateState(BaseModel):
    user: AffiliateUser
    affiliate: bool
    version: int
    cap: AffiliateCap
    history: list[AffiliateEvent]


class AffiliateChange(AffiliateState):
    replayed: bool
    changed: bool
    event: AffiliateEvent


class SuperadminSet(BaseModel):
    user_id: int
    is_superadmin: bool


class UserSuspended(BaseModel):
    user_id: int
    suspended: bool


class DeletionPlanMember(BaseModel):
    user_id: int
    role: str
    machine: bool


class DeletionPlanTeam(BaseModel):
    org_id: int
    suspended: bool
    members: list[DeletionPlanMember]
    paid_credit_micro: int
    stripe_customer_id: str | None
    last_call_at: str | None


class DeletionPlanKeptTeam(BaseModel):
    org_id: int
    new_owner_user_id: int | None


class UserDeletionPlan(BaseModel):
    user_id: int
    suspended: bool
    teams: list[DeletionPlanTeam]
    kept_teams: list[DeletionPlanKeptTeam]
    agent_user_ids: list[int]
    blockers: list[str]
    fingerprint: str


class UserDeleted(BaseModel):
    deleted_user: int
    deleted_empty_orgs: list[int]


class OrgSuspended(BaseModel):
    org_id: int
    suspended: bool


class OrgEndUsers(BaseModel):
    org_id: int
    end_users_enabled: bool
    end_user_providers: list[str]


class OrgDeleted(BaseModel):
    deleted_org: int


class OrgCredited(BaseModel):
    org_id: int
    amount_micro: int
    amount_usd: float
    balance_micro: int
    balance_usd: float
    block_id: str
    ref: str


class PromoCampaignTier(BaseModel):
    spots: int
    amount_micro: int


class PromoCampaign(BaseModel):
    code: str
    amount_micro: int
    tiers: list[PromoCampaignTier] | None
    next_amount_micro: int
    cap: int
    claimed: int
    spots_left: int
    ends_at: str | None
    video_allowed: bool
    active: bool
    note: str
    teams: int
    unspent_micro: int
    created_at: str
    updated_at: str


class PromoCampaignList(BaseModel):
    campaigns: list[PromoCampaign]

