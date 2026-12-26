"""SEP-2640 bindings for the team MCP's packaged skills."""

from __future__ import annotations

import hashlib
import re
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from functools import cache, partial
from pathlib import Path
from types import MappingProxyType
from typing import Annotated, Any, Literal

import yaml
from mcp.server.context import HandlerResult, ServerRequestContext
from mcp.server.extension import Extension, MethodBinding
from mcp.server.mcpserver.resources import FunctionResource
from mcp.shared.exceptions import MCPError
from mcp.types import INVALID_PARAMS, CacheableResult, PaginatedRequestParams, PaginatedResult, RequestParams
from mcp_types.version import MODERN_PROTOCOL_VERSIONS
from pydantic import BaseModel, Field, TypeAdapter

from .config import get_settings

EXTENSION_ID = "io.modelcontextprotocol/skills"
METHOD_LIST = "skills/list"
METHOD_GET = "skills/get"
SKILL_TTL_MS = 3_600_000

TEAM_SKILLS = (
    ("treg", "connector-skill.md"),
    ("lead-signals", "skills/lead-signals/SKILL.md"),
    ("web-access", "skills/web-access/SKILL.md"),
    ("recruit", "skills/recruit/SKILL.md"),
)
_WEB = Path(__file__).with_name("web")
_SOURCES = {f"skill://{name}/SKILL.md": (name, _WEB / path) for name, path in TEAM_SKILLS}
_UNSERVABLE = re.compile(r"<!--|\{(?:BASE|ENDPOINTS|PROVIDERS)\}|install\.sh|\| sh")
_FRONTMATTER = re.compile(r"\A---\r?\n(.*?)^---(?:\r?\n|\Z)", re.MULTILINE | re.DOTALL)
_NAME = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
_FRONTMATTER_TYPE = TypeAdapter(dict[str, str | dict[str, str]])


class SkillResource(BaseModel, frozen=True):
    uri: str
    digest: Annotated[str, Field(pattern=r"^sha256:[a-f0-9]{64}$")]
    size: Annotated[int, Field(ge=0)]


class Skill(BaseModel):
    uri: str
    frontmatter: dict[str, str | dict[str, str]]
    resources: list[SkillResource] | Literal["dynamic"]


class ListSkillsParams(PaginatedRequestParams):
    pass


class ListSkillsResult(PaginatedResult, CacheableResult):
    skills: list[Skill]


class GetSkillParams(RequestParams):
    uri: str


class GetSkillResult(CacheableResult):
    skill: Skill


def _finalize_cacheable(result: CacheableResult, protocol_version: str) -> dict[str, Any]:
    exclude = None if protocol_version in MODERN_PROTOCOL_VERSIONS else {"ttl_ms", "cache_scope"}
    return result.model_dump(mode="json", by_alias=True, exclude_none=True, exclude=exclude)


class Skills(Extension):
    identifier = EXTENSION_ID

    def __init__(
        self,
        *,
        list_skills: Callable[[ServerRequestContext[Any, Any], ListSkillsParams], Awaitable[ListSkillsResult]],
        get_skill: Callable[[ServerRequestContext[Any, Any], GetSkillParams], Awaitable[GetSkillResult]],
    ) -> None:
        self._list_skills = list_skills
        self._get_skill = get_skill

    def methods(self) -> tuple[MethodBinding, ...]:
        return (
            MethodBinding(METHOD_LIST, ListSkillsParams, self._handle_list),
            MethodBinding(METHOD_GET, GetSkillParams, self._handle_get),
        )

    async def _handle_list(self, ctx: ServerRequestContext[Any, Any], params: ListSkillsParams) -> HandlerResult:
        return _finalize_cacheable(await self._list_skills(ctx, params), ctx.protocol_version)

    async def _handle_get(self, ctx: ServerRequestContext[Any, Any], params: GetSkillParams) -> HandlerResult:
        return _finalize_cacheable(await self._get_skill(ctx, params), ctx.protocol_version)


@dataclass(frozen=True)
class _Entry:
    text: str
    frontmatter: Mapping[str, str | Mapping[str, str]]
    resource: SkillResource

    def skill(self) -> Skill:
        return Skill(uri=self.resource.uri, frontmatter=dict(self.frontmatter), resources=[self.resource])


def _frontmatter(text: str, expected_name: str) -> dict[str, str | dict[str, str]]:
    match = _FRONTMATTER.match(text)
    if match is None:
        raise ValueError(f"{expected_name}: missing skill frontmatter")
    fields = _FRONTMATTER_TYPE.validate_python(yaml.safe_load(match[1]), strict=True)
    name, description = fields.get("name"), fields.get("description")
    if name != expected_name or len(expected_name) > 64 or not _NAME.fullmatch(expected_name):
        raise ValueError(f"{expected_name}: invalid skill name")
    if not isinstance(description, str) or not 1 <= len(description) <= 1024:
        raise ValueError(f"{expected_name}: invalid skill description")
    return fields


@cache
def _entries(base_url: str) -> Mapping[str, _Entry]:
    entries = {}
    for uri, (name, path) in _SOURCES.items():
        text = path.read_bytes().decode("utf-8").replace("{BASE}", base_url)
        if match := _UNSERVABLE.search(text):
            raise AssertionError(f"{name}: forbidden content in a served skill ({match[0]!r})")
        fields = _frontmatter(text, name)
        frontmatter = MappingProxyType({
            key: MappingProxyType(value) if isinstance(value, dict) else value
            for key, value in fields.items()
        })
        raw = text.encode("utf-8")
        resource = SkillResource(uri=uri, size=len(raw), digest="sha256:" + hashlib.sha256(raw).hexdigest())
        entries[uri] = _Entry(text, frontmatter, resource)
    return MappingProxyType(entries)


def _current() -> Mapping[str, _Entry]:
    return _entries(get_settings().public_url.rstrip("/"))


def serves(uri: object) -> bool:
    return isinstance(uri, str) and uri in _SOURCES


async def _list_skills(_ctx: ServerRequestContext[Any, Any], params: ListSkillsParams) -> ListSkillsResult:
    if params.cursor is not None:
        raise MCPError(code=INVALID_PARAMS, message="Invalid skills cursor")
    return ListSkillsResult(skills=[entry.skill() for entry in _current().values()], ttl_ms=SKILL_TTL_MS)


async def _get_skill(_ctx: ServerRequestContext[Any, Any], params: GetSkillParams) -> GetSkillResult:
    if not serves(params.uri):
        raise MCPError(code=INVALID_PARAMS, message=f"Unknown skill: {params.uri}")
    return GetSkillResult(skill=_current()[params.uri].skill(), ttl_ms=SKILL_TTL_MS)


async def _read(uri: str) -> str:
    return _current()[uri].text


def resources() -> list[FunctionResource]:
    return [
        FunctionResource(
            uri=uri, name=str(entry.frontmatter["name"]), mime_type="text/markdown",
            fn=partial(_read, uri), description=str(entry.frontmatter["description"]),
        )
        for uri, entry in _current().items()
    ]


extension = Skills(list_skills=_list_skills, get_skill=_get_skill)
