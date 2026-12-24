"""Capability pins and the local-run grant of a team's own tool CLIs."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from pydantic import BaseModel


class CapabilityPinView(BaseModel):
    id: int
    capability: str
    provider: str
    created_by: str
    created_at: datetime


class CapabilityPinSet(BaseModel):
    capability: str
    provider: str
    alternatives: list[str]


class CapabilityPinCleared(BaseModel):
    capability: str
    pinned: bool


class LocalRunGrant(BaseModel):
    """The process material for one local run: `inject` items the client applies by delivery
    (env, argv or broker). Credential values cross the wire here, audited by `audit_id`."""

    bin: str
    inject: list[dict[str, Any]]
    ttl_seconds: int | None
    install: Any
    noninteractive: list[Any]
    warnings: list[str]
    errors: list[Any]
    redact_output: bool
    audit_id: int


class LocalRunReport(BaseModel):
    ok: bool
    marked_invalid: list[str]
