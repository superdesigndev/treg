"""Response models for connection, OAuth, end-user and health routes."""

from typing import Any, Literal

from pydantic import BaseModel

ExpiryState = Literal["fresh", "expiring", "expired", "unknown"]


class ScopeDetail(BaseModel):
    scope: str
    label: str


class BilledRates(BaseModel):
    read_per_result_usd: float
    write_per_call_usd: float
    write_with_link_usd: float


class AuthorizationMethodListing(BaseModel):
    name: str
    display_name: str
    in_review: bool
    capabilities_in_review: list[str]
    capabilities: list[str]
    description: str
    connect_capability: str
    action_label: str
    missing_message: str
    capability_intros: dict[str, str]
    capability_details: dict[str, list[str]]
    capability_labels: dict[str, str]
    capability_help: dict[str, str]
    capability_action_labels: dict[str, str]
    configured: bool
    consent_notice: str


class OAuthProviderListing(BaseModel):
    service: str
    display_name: str
    category: str
    summary: str
    scope_detail: dict[str, list[ScopeDetail]]
    capabilities: list[str]
    permission_capabilities: list[str]
    default_capability: str
    connect_default_capability: str
    resource_label: str
    resource_plural: str
    supports_discovery: bool
    has_identity: bool
    auth_kind: str
    enabled: bool
    token_label: str
    token_placeholder: str
    setup_url: str
    setup_action_label: str
    setup_steps: list[str]
    setup_note: str
    probe_cost_micro: int
    extra_credential_note: str
    extra_credential_label: str
    needs_extra_credential: bool
    base_url: str
    docs_url: str
    consent_notice: str
    configured: bool
    authorization_methods: list[AuthorizationMethodListing]
    metered: bool
    billed_rates: BilledRates | None = None


class OAuthStartOut(BaseModel):
    state: str
    consent_url: str
    redirect_uri: str
    connect_guidance: str
    end_user: str | None = None
    provider: str | None = None
    expires_in_seconds: int | None = None


class EndUserLimits(BaseModel):
    daily_cap_micro: int | None
    calls_per_day: int | None


class EndUserSummary(BaseModel):
    end_user: str
    label: str | None
    created_by: str | None
    created_at: str
    providers: list[str]
    limits: EndUserLimits
    needs_attention: bool


class EndUserPage(BaseModel):
    end_users: list[EndUserSummary]
    total: int
    next: str | None


class EndUserConnection(BaseModel):
    provider: str
    authorization_method: str
    account: str | None
    account_id: str | None
    capabilities: list[str]
    status: str
    expiry_state: ExpiryState
    expires_at: str | None
    needs_reconnect: bool
    added_by: str | None
    connected_at: str


class EndUserDetail(BaseModel):
    end_user: str
    label: str | None
    created_by: str | None
    created_at: str
    limits: EndUserLimits
    connections: list[EndUserConnection]


class EndUserLimitsOut(BaseModel):
    end_user: str
    limits: EndUserLimits


class EndUserConnectionRemoved(BaseModel):
    end_user: str
    provider: str
    removed: int


class EndUserRemoved(BaseModel):
    end_user: str
    removed_connections: int


class Connection(BaseModel):
    id: int
    name: str
    kind: str
    provider: str
    authorization_method: str
    resource_name: str
    needs_reconnect: bool
    resource_ref: str
    scopes: list[str]
    health: str
    health_detail: str
    refreshable: bool
    expiry_state: ExpiryState
    expires_at: str | None
    last_refresh_at: str | None
    last_error: str
    owner: str
    created_at: str


class ConnectionListItem(Connection):
    paused: bool | None = None
    paused_message: str | None = None
    provider_display_name: str | None = None
    capabilities: list[str] | None = None
    scopes_in_review: list[str] | None = None
    review_note: str | None = None
    authorization_method_label: str | None = None
    supports_discovery: bool | None = None
    resource_label: str | None = None
    missing_capabilities: list[str] | None = None
    extra_credential_note: str | None = None
    extra_credential_label: str | None = None
    needs_extra_credential: bool | None = None


class ConnectionWithTool(Connection):
    tool: str
    ready: bool


class OAuthStatus(BaseModel):
    status: str
    secret_id: int | None
    detail: str
    name: str


class ConnectionResource(BaseModel):
    id: Any
    label: Any
    raw: Any


class ConnectionResources(BaseModel):
    provider: str
    resource_label: str
    resource_plural: str
    resource_scoped: bool
    selected: str
    resources: list[ConnectionResource]
    setup_required: bool
    setup_detail: str


class ConnectionRevoked(BaseModel):
    deleted: int
    removed_tools: list[str]


class CredentialHealth(BaseModel):
    secret_id: int
    name: str
    owner: str
    kind: str
    status: str
    detail: str
    checked_at: str | None
    provider: str
    refreshable: bool
    expiry_state: ExpiryState
    expires_at: str | None


class CredentialHealthListItem(CredentialHealth):
    needs_reconnect: bool


class HealthRun(BaseModel):
    checked: int
    invalid: list[CredentialHealth]
    expiring: list[CredentialHealth]
    all: list[CredentialHealth]
