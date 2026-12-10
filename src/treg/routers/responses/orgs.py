"""Response models for the team routes in `routers/orgs.py`."""

from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, Field


class TeamCredential(BaseModel):
    """A team the caller just created or joined, with a Default key for it."""

    org: str
    org_id: int
    name: str
    role: str
    token: str


class OrgCreated(TeamCredential):
    """A newly created team; `campaign_credit_micro` is set only when a promo campaign funded it."""

    campaign_credit_micro: int | None = None
    signup_credit: str | None = None


class OrgEntry(BaseModel):
    org_id: int
    slug: str
    name: str
    role: str
    active: bool
    demo: bool
    end_users_enabled: bool
    tool_count: int
    avatar_url: str | None


class Home(BaseModel):
    """Bare `treg`: the account, and the team when one resolves (`team` is null otherwise)."""

    account: str
    teams: int
    team: str | None
    catalog_tools: str
    account_hint: str | None = None
    role: str | None = None
    balance_micro: int | None = None
    own_tools: list[str] | None = None


class InviteCreated(BaseModel):
    code: str
    email: str
    role: str
    org_id: int
    expires_at: str


class MyInvite(BaseModel):
    id: int
    org: str
    org_id: int
    name: str
    role: str
    invited_by: str
    landing: str | None
    expires_at: str | None
    created_at: str | None


class PendingInvite(BaseModel):
    id: int
    email: str
    role: str
    invited_by: str
    expires_at: str | None
    created_at: str


class InviteRevoked(BaseModel):
    revoked_invite: int


class MemberView(BaseModel):
    user_id: int
    email: str
    role: str
    daily_call_cap: int
    used_today: int
    daily_spend_cap_micro: int | None
    effective_daily_spend_cap_micro: int | None
    spent_today_micro: int
    tool_access: list[str] | None
    project_access: list[int | str] | None
    local_run_enabled: bool
    is_agent: bool
    name: str | None
    created_by: str
    avatar_url: str | None


class TeamAdmin(BaseModel):
    email: str
    role: str


class MemberCap(BaseModel):
    user_id: int
    org_id: int
    daily_call_cap: int


class MemberSpendCap(BaseModel):
    user_id: int
    org_id: int
    daily_spend_cap_micro: int | None
    effective_daily_spend_cap_micro: int | None
    spent_today_micro: int


class MemberAccess(BaseModel):
    user_id: int
    org_id: int
    tool_access: list[str] | None
    project_access: list[int | str] | None
    local_run_enabled: bool


class MyUsage(BaseModel):
    org: str
    used_today: int
    cap: int
    daily_spend_cap_micro: int | None
    spent_today_micro: int


class MemberRemoved(BaseModel):
    removed: int


class MemberRole(BaseModel):
    user_id: int
    role: str
    org_id: int


class LeftOrg(BaseModel):
    left_org: int


class OrgDeleted(BaseModel):
    deleted_org: int


class AgentCreated(BaseModel):
    token: str
    name: str
    email: str
    org: str
    user_id: int
    api_key_id: int
    role: str
    daily_call_cap: int
    daily_spend_cap_micro: int | None
    tool_access: list[str] | None
    project_access: list[int | str] | None
    local_run_enabled: bool
    pinned_tags: dict[str, str] | None
    note: str


class AgentView(BaseModel):
    user_id: int
    name: str
    email: str
    role: str
    daily_call_cap: int
    used_today: int
    tool_access: list[str] | None
    project_access: list[int | str] | None
    local_run_enabled: bool
    pinned_tags: dict[str, str] | None
    created_at: datetime
    created_by: str
    promoted_from: str
    connected: bool


class AgentConnection(BaseModel):
    connected: bool


class FirstCall(BaseModel):
    tool: str | None
    at: str


class TeamFirstCall(BaseModel):
    connected: bool
    first_call: FirstCall | None


class AgentCheckin(BaseModel):
    connected: bool
    you: str
    org: str


class ObservedAgent(BaseModel):
    member: str
    client: str
    calls_30d: int
    used_today: int
    last_seen: datetime | str


class AgentRevoked(BaseModel):
    revoked: bool
    email: str


class UsageTotals(BaseModel):
    call: int
    local_run: int
    server_run: int
    total: int


class UsageByUser(BaseModel):
    user_email: str
    call: int
    local_run: int
    server_run: int
    total: int


class UsageByTool(BaseModel):
    name: str
    total: int


class UsageByDay(BaseModel):
    day: str
    total: int


class LedgerSpend(BaseModel):
    spend_micro: int
    spend_usd: float
    billed_calls: int


class OrgUsage(BaseModel):
    """Usage counts over a window. Only `days`, `since`, `ready` (and `history_from` once the usage
    rollup exists) are present while `ready` is false."""

    days: int
    since: str
    history_from: str | None = None
    ready: bool
    totals: UsageTotals | None = None
    by_user: list[UsageByUser] | None = None
    by_tool: list[UsageByTool] | None = None
    by_day: list[UsageByDay] | None = None
    spend: LedgerSpend | None = None


class SpendSeries(BaseModel):
    id: str
    name: str
    spent_micro: int
    slot: int | None = None
    members: int | None = None


class SpendBucket(BaseModel):
    start: str
    parts: dict[str, int]
    charges: int


class SpendRanking(BaseModel):
    id: str
    name: str
    spent_micro: int
    charges: int


class SpendKeyOption(BaseModel):
    id: int
    name: str
    spent_micro: int


class SpendProviderOption(BaseModel):
    id: str
    spent_micro: int
    name: str


class SpendOptions(BaseModel):
    keys: list[SpendKeyOption]
    providers: list[SpendProviderOption]


class UsageSpend(BaseModel):
    """Billed spend bucketed for a chart. Only `ready` and `history_from` are present while `ready`
    is false."""

    ready: bool
    history_from: str | None
    from_: str | None = Field(default=None, alias="from")
    to: str | None = None
    group: str | None = None
    stack: str | None = None
    spent_micro: int | None = None
    charges: int | None = None
    series: list[SpendSeries] | None = None
    buckets: list[SpendBucket] | None = None
    ranking: list[SpendRanking] | None = None
    options: SpendOptions | None = None


class TagKeys(BaseModel):
    seen: list[str]
    budgetable: list[str]
    primary: str


class TagUsageRow(BaseModel):
    value: str
    charged_micro: int
    charged_usd: float
    calls: int


class UsageByTag(BaseModel):
    key: str
    days: int
    since: str
    rows: list[TagUsageRow]
    attributed_micro: int
    unattributed_micro: int
    total_micro: int
    total_usd: float


class OrgRenamed(BaseModel):
    org_id: int
    org: str
    previous_slug: str | None
    name: str


class OrgSettings(BaseModel):
    daily_cap_micro: int
    daily_cap_set_by_team: int | None
    platform_default_micro: int
    member_daily_spend_cap_micro: int | None
    platform_overflow: bool
    own_key_fallback: bool
    archive: bool
    archive_opt_out_at: str | None
    budget_dims: list[str]
    primary_dim: str
    connect_return_hosts: list[str]
    end_user_daily_cap_micro: int | None
    end_user_calls_per_day: int | None
    end_user_providers_allowed: list[str]
    end_user_providers: list[str]


class TagBudgetView(BaseModel):
    dim: str
    val: str
    is_default: bool
    daily_cap_micro: int | None
    monthly_cap_micro: int | None
    calls_per_day: int | None
    status: str | None
    note: str | None
    updated_at: str | None


class TagBudgetKey(BaseModel):
    dim: str
    val: str


class TagBudgetDeleted(BaseModel):
    deleted: TagBudgetKey


class ProjectView(BaseModel):
    id: int
    name: str
    slug: str
    created_by: str
    created_at: datetime
    tool_count: int | None = None


class ProjectDeleted(BaseModel):
    deleted: int
    tools_made_org_wide: int


class DenyRuleView(BaseModel):
    id: int
    host: str
    path_prefix: str
    method: str
    user_id: int | None
    scope: str
    project_id: int | None
    verdict: str
    note: str
    created_by: str
    created_at: datetime


class CliDenyPattern(BaseModel):
    pattern: str
    source: str


class CliDeny(BaseModel):
    tool: str
    enabled: bool
    patterns: list[CliDenyPattern]


class DenyRuleDeleted(BaseModel):
    deleted: int
