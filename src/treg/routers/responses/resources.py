"""Response models for secret, tool, skill and bundle routes."""

from typing import Any

from pydantic import BaseModel


class SecretView(BaseModel):
    id: int
    name: str
    kind: str
    owner: str
    bundle_id: int | None


class Deleted(BaseModel):
    deleted: int


class ToolView(BaseModel):
    id: int
    name: str
    owner: str
    base_url: str
    host: str
    bindings: list[dict[str, Any]]
    health_check: dict[str, Any] | None
    examples: list[dict[str, Any]]
    cli: dict[str, Any] | None
    server_runnable: bool
    project_id: int | None
    bundle_id: int | None


class BundleSummary(BaseModel):
    id: int
    name: str
    owner: str


class BundleView(BundleSummary):
    recipe: str
    files: dict[str, Any]
    tools: list[ToolView]
    secrets: list[SecretView]


class AnalyzedSecret(BaseModel):
    name: str
    source: str
    ref: str
    present: bool


class CliPreview(BaseModel):
    source: str
    bin: Any
    enabled: bool | None = None
    needs_credential: bool | None = None
    verified: bool | None = None
    reason: str | None = None


class AnalyzedSkill(BaseModel):
    name: str
    kind: str
    base_url: str | None
    secrets: list[AnalyzedSecret]
    gaps: list[str]
    ready: bool
    already: bool
    cli: CliPreview | None
    recipe_chars: int


class SkillAnalysis(BaseModel):
    skills: list[AnalyzedSkill]


class SkillImportResult(BaseModel):
    name: str
    ok: bool
    kind: str | None = None
    skipped: bool | None = None
    error: str | None = None


class SkillImport(BaseModel):
    results: list[SkillImportResult]
