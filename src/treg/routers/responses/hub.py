"""The tool hub's maker and review routes (`/hub/*`, `/admin/hub/*`)."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel


class ListingUpdate(BaseModel):
    state: str
    version: int | None
    pricing: dict[str, Any] | None
    reason: str | None


class ListingState(BaseModel):
    """Where the tool's place in search stands: none, requested, approved, rejected or unlisted."""

    state: str
    reason: str | None = None
    capability: str | None = None
    update: ListingUpdate | None = None
    reviewed: bool | None = None
    requested_at: str | None = None
    decided_at: str | None = None


class HubDataSummary(BaseModel):
    rows: int
    bytes: int


class HubToolVersion(BaseModel):
    """One version of a hub tool as its maker reads it. Another team reads the public contract
    only: no `listing`, `uses`, `created_by` or `check_result`, plus `made_of`."""

    tool_id: str
    version: int
    kind: str
    status: str
    summary: str
    writes: bool
    price_usd: float
    pricing: dict[str, Any]
    listed: bool
    listing: ListingState | None = None
    public_log: bool
    price_label: str
    uses: list[Any] | None = None
    inputs: dict[str, Any]
    capability: str | None
    output: Any
    limits: dict[str, Any]
    created_by: str | None = None
    created_at: str
    check_result: dict[str, Any] | None = None
    data: HubDataSummary | None
    made_of: int | None = None
    script: str | None = None
    check: dict[str, Any] | None = None
    readme: str | None = None


class MyHubToolVersion(HubToolVersion):
    health: str
    fails_in_a_row: int
    last_run_at: str | None
    price_range: str
    price_from_tests: bool
    price_samples: int
    price_low_micro: int | None
    price_high_micro: int | None
    runs_30d: int
    earned_30d_micro: int


class HubPublished(BaseModel):
    """A published version and its check run's verdict. `call` and `page` once live; `message`
    while it waits for treg's review."""

    tool_id: str
    version: int
    status: str
    kind: str
    check: dict[str, Any]
    price_note: str | None = None
    call: str | None = None
    page: str | None = None
    message: str | None = None


class HubRunUsage(BaseModel):
    cost_micro: int
    steps_micro: int
    price_micro: int


class HubRunView(BaseModel):
    """One finished run. The caller's team reads `output` and `caller_email`; the maker's team
    reads `log` and the full `error`."""

    run_id: str
    tool_id: str
    version: int
    status: str
    started_at: str
    finished_at: str | None
    duration_ms: int | None
    steps: int | None
    inputs: dict[str, Any] | None
    trace: list[Any] | None
    usage: HubRunUsage
    you_are: str
    kind: str
    output: dict[str, Any] | None = None
    caller_email: str | None = None
    error: dict[str, Any] | None = None
    log: list[Any] | None = None


class HubEarningsDay(BaseModel):
    day: str
    runs: int
    ok: int
    failed: int
    earned_micro: int
    avg_price_micro: int


class HubEarnings(BaseModel):
    tool_id: str
    days: int
    earned_micro: int
    runs: int
    avg_price_micro: int
    by_day: list[HubEarningsDay]


class HubRetired(BaseModel):
    tool_id: str
    status: str
    versions: int


class HubSettingsChanged(BaseModel):
    """Exactly the fields the PATCH set."""

    tool_id: str
    version: int
    pricing: dict[str, Any] | None = None
    price_label: str | None = None
    pending_price_usd: float | None = None
    message: str | None = None
    listed: bool | None = None
    listing: ListingState | None = None
    public_log: bool | None = None


class HubHealthRun(BaseModel):
    run_id: str
    at: str
    status: str
    kind: str
    steps: int | None
    cost_micro: int | None
    price_micro: int | None
    ms: int | None
    error: Any


class HubToolHealth(BaseModel):
    tool_id: str
    version: int
    status: str
    health: str
    fails_in_a_row: int
    last_run_at: str | None
    last_check: dict[str, Any] | None
    runs: list[HubHealthRun]


class HubListingRequest(BaseModel):
    tool_id: str
    state: str
    reason: str | None
    capability: str | None
    proposed_capability: str
    proposed_capability_description: str
    proposed_capability_providers: int
    requested_by: str | None
    requested_at: str
    decided_by: str | None
    decided_at: str | None
    live: bool
    version: int | None = None
    kind: str | None = None
    summary: str | None = None
    price_label: str | None = None
    uses: list[Any] | None = None
    check: str | None = None
    script: str | None = None
    steps: Any = None
    own_tools: list[dict[str, str]] | None = None


class HubListingDecision(BaseModel):
    tool_id: str
    listed: bool
    listing: ListingState


class HubUpdateSide(BaseModel):
    version: int
    kind: str
    summary: str
    price_label: str
    uses: list[Any]
    capability: str | None
    check: str | None


class HubPendingUpdate(BaseModel):
    tool_id: str
    now: HubUpdateSide | None
    new: HubUpdateSide | None
    new_price_usd: float | None
    code_diff: str
    own_tools: list[dict[str, str]]
    fields_lost: list[str]
