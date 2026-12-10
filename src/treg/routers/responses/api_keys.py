"""Response models for the managed API-key routes in `routers/api_keys.py` and the provider-resource
listing in `routers/provider_resources.py`."""

from __future__ import annotations

from typing import Annotated, Any

from pydantic import BaseModel, Field


class ApiKeyView(BaseModel):
    id: int
    membership_id: int | None
    user_id: int | None
    identity: str
    assigned_name: str
    assigned_type: str
    kind: str
    name: str
    safe_prefix: str | None
    state: str
    created_by: str
    created_at: str | None
    last_used_at: str | None
    disabled_at: str | None
    revoked_at: str | None
    deleted_at: str | None
    replacement_key_id: int | None
    can_rename: bool
    can_disable: bool
    can_enable: bool
    can_revoke: bool
    can_rotate: bool
    can_hide: bool


class ApiKeySecret(ApiKeyView):
    """A key with its secret, shown once."""

    secret: str
    note: str


class AgentKeyRevoked(BaseModel):
    """Revoking an agent's key removes the agent itself."""

    id: int
    state: str
    agent_revoked: bool


ApiKeyStateChange = Annotated[ApiKeyView | AgentKeyRevoked, Field(union_mode="left_to_right")]


class KeySpendLine(BaseModel):
    spent_micro: int
    charges: int


class KeySpend(KeySpendLine):
    id: int


class ApiKeySpend(BaseModel):
    ready: bool
    days: int
    since: str
    keys: list[KeySpend]
    unattributed: KeySpendLine | None


class ApiKeyHidden(BaseModel):
    id: int
    hidden: bool


class ApiKeyEvent(BaseModel):
    id: int
    action: str
    actor: str
    identity: str
    created_at: str | None


class ProviderResource(BaseModel):
    """A resource treg recorded for the team, or one listed live from the team's own provider
    account (`X-Treg-Resource-Source: byok`), whose timestamps are the provider's own values."""

    id: int | str
    provider: str
    kind: str
    upstream_id: str | int | None
    display_name: Any
    created_by: str | None
    source_call_id: str | None
    status: str
    created_at: Any
    updated_at: Any
    deleted_at: str | None
    state: str | None = None
    expires_at: str | None = None
    seconds_left: int | None = None
    details: dict[str, Any] | None = None
    paid_micro: int | None = None


class ProviderResourceAlert(BaseModel):
    level: str
    text: str


class ProviderResourceStatusOk(BaseModel):
    id: int
    name: str | None
    ended: bool | None = None
    expires_at: str | None
    expires_label: str
    balance: str | None
    balance_total: str | None
    currency: str | None
    balance_label: str
    alerts: list[ProviderResourceAlert]
    error: None


class ProviderResourceStatusError(BaseModel):
    id: int
    error: str


ProviderResourceStatus = Annotated[
    ProviderResourceStatusOk | ProviderResourceStatusError,
    Field(union_mode="left_to_right"),
]
