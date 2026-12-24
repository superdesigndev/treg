"""A team's call and run history: `/calls`, `/calls/{call_ref}`, `/calls/{call_id}/result`,
`/runs` and the merged `/activity` feed."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel


class AsyncTaskView(BaseModel):
    """What happened to a metered async submission after it was reserved."""

    status: str
    task_id: str | None
    reserved_micro: int
    settled_micro: int | None
    created_at: str | None
    completed_at: str | None
    error: str | None
    result_url: str | None
    fetch_command: str | None
    ttl_note: str | None


class CallRow(BaseModel):
    """One audited call. Analytics, not an invoice: rows can be shed under load."""

    id: int
    user_email: str | None
    tool_name: str | None
    method: str | None
    path: str | None
    status_code: int
    kind: str | None
    client: str | None
    api_key_id: int | None
    api_key_name: str | None
    api_key_prefix: str | None
    endpoint_id: str | None
    provider: str | None
    credential_tier: str | None
    cached: bool | None
    has_result: bool
    cost_estimated_micro: int | None
    cost_observed_micro: int | None
    cost_charged_micro: int | None
    duration_ms: int | None
    response_bytes: int | None
    params_hash: str | None
    refused_by: str | None
    call_ref: str | None
    budget_dim: str | None
    budget_val: str | None
    tags: dict[str, Any] | None
    created_at: str
    async_task: AsyncTaskView | None


class RunRow(BaseModel):
    """One CLI run: `where` is "server" (id `s…`) or "local" (id `l…`, a local run's grant)."""

    id: str
    user_email: str | None
    tool: str | None
    argv: Any
    exit_code: int | None
    duration_ms: int | None
    where: str
    client: str | None
    api_key_id: int | None
    api_key_name: str | None
    api_key_prefix: str | None
    created_at: str


class ActivityCallRow(CallRow):
    source: str


class ActivityRunRow(RunRow):
    source: str


class ActivityFeed(BaseModel):
    rows: list[ActivityCallRow | ActivityRunRow]
    next: str | None
    old_records: str | None = None


class CallView(BaseModel):
    id: int
    call_ref: str | None
    user_email: str | None
    tool_name: str | None
    method: str | None
    path: str | None
    status_code: int
    kind: str | None
    client: str | None
    api_key_id: int | None
    api_key_name: str | None
    api_key_prefix: str | None
    endpoint_id: str | None
    provider: str | None
    credential_tier: str | None
    cost_estimated_micro: int | None
    cost_observed_micro: int | None
    cost_charged_micro: int | None
    duration_ms: int | None
    response_bytes: int | None
    refused_by: str | None
    budget_dim: str | None
    budget_val: str | None
    tags: dict[str, Any] | None
    created_at: str | None


class LedgerLine(BaseModel):
    kind: str
    amount_micro: int
    endpoint_id: str | None
    created_at: str | None


class CallLookup(BaseModel):
    """One call by its call ref: the audit row (null when shed), its async task and the ledger's
    durable view of the same reference."""

    call: CallView | None
    async_task: AsyncTaskView | None
    ledger: list[LedgerLine]
    charged_micro: int


class OmittedBody(BaseModel):
    """A request body over the archive's limit: its digest and size, the bytes not on file. Both
    null when the marker cannot be read."""

    sha256: str | None
    size_bytes: int | None


class StoredRequest(BaseModel):
    """The vendor-facing request before credential injection, as the archive recorded it."""

    method: str
    url: str
    body_text: str | None
    body_omitted: OmittedBody | None = None


class StoredResponse(BaseModel):
    """The archived answer: `body_text` is the provider's answer as text, relayed as stored.
    An async task's terminal answer carries no `fetched_at`, `origin` or `version`. A page
    (`offset`/`limit`) adds `offset`, `total_chars` and `next_offset`; `opted_out_rows` counts
    the rows the people opt-out removed."""

    status_code: int | None
    media_type: str | None
    size_bytes: int | None
    body_text: str | None
    fetched_at: str | None = None
    origin: str | None = None
    version: int | None = None
    offset: int | None = None
    total_chars: int | None = None
    next_offset: int | None = None
    opted_out_rows: int | None = None


class ChildCall(BaseModel):
    id: int
    call_ref: str | None
    endpoint_id: str | None
    provider: str | None
    status_code: int
    has_result: bool


class CallResult(BaseModel):
    """What one call asked and what came back, from the archive. `stored` false with a `note`
    when there is no copy; a routed call lists its `children`."""

    id: int
    call_ref: str | None
    endpoint_id: str | None
    provider: str | None
    credential_tier: str | None
    method: str | None
    path: str | None
    status_code: int
    cached: bool | None
    created_at: str | None
    stored: bool
    note: str | None
    request: StoredRequest | None
    response: StoredResponse | None
    children: list[ChildCall] | None = None
    served_call_ref: str | None = None
    served_endpoint_id: str | None = None
    served_provider: str | None = None
    download_url: str | None = None
    content_type: str | None = None
    size_bytes: int | None = None
    expires_at: str | None = None
