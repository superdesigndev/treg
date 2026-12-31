"""The MCP front door — treg's own operations, exposed to an agent that has no terminal.

A coding agent reaches treg through the CLI, and the skill tells it which commands to run. An agent
inside ChatGPT or a Codex plugin has no CLI, and telling it to install one is where the visitor
leaves. This module is the other door: a small tool set over MCP, so an agent can search the catalog, read
a price and make the call without anything being installed first.

**The catalog is data.** One tool searches it, one reads an entry, and one
calls an endpoint. Exposing every endpoint as its own MCP tool would flood the model's context with
2,600 schemas and make the catalog unusable, which is the opposite of the point.

**One implementation of the rules.** Nothing here re-implements what touches money, tenancy or
credentials. The call tools run the call road `/call/` runs (`mcp_calls`), which enforces the
per-member tool ACL, deny rules, the daily caps, the balance reserve and the settle, as the caller
the MCP credential proves and from the MCP request's own address: a tool's arguments reach the
provider and never speak for the caller. Every other tool calls the function its HTTP route calls,
as the member the credential proves (`_member`) or, for a catalog read, as the reader it names
(`CatalogReader`). No tool sends a request to treg's own HTTP API, whose headers would speak for the
caller. A second entrance that re-implemented any of that is exactly how one copy quietly stops
being enforced.

The **catalog** is read directly from `catalog_store` rather than through the API, because it is
already parsed in memory and answering from it takes ~1 ms. That is a performance choice, not a
permission one: every tool requires a credential, and the transport refuses an uncredentialed call
before it reaches any of them.

**Headers are not identity.** The SDK's own docstring says it and it is worth repeating: the bearer
token arriving on an MCP request is client-supplied input. It is validated against the database on
every call by the same code the HTTP API uses — never trusted because it looks well-formed.

Transport is **stateless streamable HTTP with JSON responses**: production runs more than one
instance, and a session-bound transport would need sticky routing to be reliable.

Mounting has one trap, and it is silent: `app.mount()` does NOT run the mounted app's lifespan, and
the session manager initialises its task group there — every request then fails with "Task group is
not initialized". `bootstrap.py` composes this module's lifespan with its own; see `mcp_lifespan`.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import hmac
import inspect
import json
import logging
import math
import os
import re
import time
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from dataclasses import asdict, dataclass, replace
from decimal import Decimal, InvalidOperation
from functools import partial, wraps
from itertools import takewhile
from collections.abc import Awaitable, Callable, Mapping
from typing import Annotated, Any, Literal, NamedTuple, TypedDict, get_type_hints

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, StrictFloat, TypeAdapter, ValidationError, WithJsonSchema
from pydantic_core import PydanticSerializationError, to_json
from urllib.parse import parse_qsl, quote, unquote, urlencode, urlsplit

import httpx
from fastapi import HTTPException
from fastapi.encoders import jsonable_encoder
from mcp.server import MCPServer
from mcp.server.context import CallNext, HandlerResult, ServerRequestContext
from mcp.server.mcpserver import Context
from mcp.server.transport_security import TransportSecuritySettings
from mcp.shared.exceptions import MCPError
from mcp.types import (
    INVALID_PARAMS, METHOD_NOT_FOUND, AudioContent, CallToolResult, PaginatedRequestParams, TextContent, ToolAnnotations,
)
from mcp_types.methods import validate_client_request
from mcp_types.version import MODERN_PROTOCOL_VERSIONS
from starlette.datastructures import Headers
from starlette.responses import JSONResponse

from . import analytics, call_variant, client_ip, hints, jsonshape, jsontext, mcp_calls, mcp_files, mcp_skills, oauth_providers
from .application import catalog_find as find_app
from .application import callers, daily_free
from .application import media as media_app
from .application import feedback as feedback_app
from .application import catalog_search as search_app
from .application import discovery_events, old_calls, output_experiments, public_skills, skill_suggestion
from .application.caller_keys import caller_key
from .application import call_events as call_events_app
from .application import tasks as tasks_app
from .application.call import cost as call_cost
from .application.call import route_rules as route_rules_app
from .application.call.evidence import platform_answer_mask
from .application.call.service import answer_copy_forbidden
from .application.call.run import CallCrashed, CallSaturated
from .application.call.types import CallOptions, ClientInfo, Origin
from .application.catalog_reader import CatalogReader
from .application import auth as auth_use_cases
from .bootstrap_handlers import SATURATED, SATURATED_HEADERS, report_busy, token_refusal
from .domain.governance import teams
from .domain.identity.access import Caller, identify, require_member
from .infra.db import answers_db_busy, session_maker
from .domain import asynctasks
from .domain.catalog import params as catalog_params
from .domain.catalog import results as catalog_results
from .domain.catalog import store as catalog_store
from .domain.catalog.routing import paths as routing_paths
from .domain.catalog.routing.contracts import adapter_accepts, canonical_identity, split_values, invalid_identity
from .routers.views import catalog as catalog_views
from .routers.views import prices as price_arms
from .capacity_notice import is_admission_refusal, is_balance_refusal
from .client_identity import _norm_client, printable_ascii
from .config import PRIMARY_SLOT, Settings, get_settings, platform_setting_name
from .ids import is_sponsored_call_id
from .mcp_files import DownloadOut
from .feedback_contract import (
    FEEDBACK_DESCRIPTION, MARK_DESCRIPTION, REVIEW_ROWS_DESCRIPTION, REVIEW_USEFULNESS, FeedbackCategory, MarkBasis,
    MarkVerdict, ReviewUsefulness,
)
from .domain.catalog.stats import EndpointObservationReader, call_band
from .infra import org_traffic, request_cpu

_READS = ToolAnnotations(read_only_hint=True, destructive_hint=False, open_world_hint=False,
                         idempotent_hint=True)
_CALLS = ToolAnnotations(read_only_hint=False, destructive_hint=True, open_world_hint=True,
                         idempotent_hint=False)
_TASK_STATUS = ToolAnnotations(title="Check async task", read_only_hint=False, destructive_hint=False,
                               idempotent_hint=False, open_world_hint=True)
_ANON_MCP_PROPS = {"$process_person_profile": False, "$geoip_disable": True}

# The base a call tool's request is built on (`mcp_calls.REQUESTS`): never sent, only read.
_INTERNAL_BASE = str(mcp_calls.REQUESTS.base_url).rstrip("/")
_endpoint_observation_reader: EndpointObservationReader | None = None


def configure_endpoint_observation_reader(reader: EndpointObservationReader) -> None:
    """Bind the process reader assembled by bootstrap to MCP."""
    global _endpoint_observation_reader
    _endpoint_observation_reader = reader


def clear_endpoint_observation_reader(reader: EndpointObservationReader) -> None:
    """Unbind only the reader owned by the lifespan that is stopping."""
    global _endpoint_observation_reader
    if _endpoint_observation_reader is reader:
        _endpoint_observation_reader = None


_BALANCE_HINT = ("Do not retry paid catalog calls until a team admin adds funds under Team → Billing "
                 "in the treg dashboard. The team's prepaid balance is not enough for this call. "
                 "Switching to another paid catalog provider will also fail. Free tools, available "
                 ":free variants and tools marked own_key: true can still run.")

_BALANCE_AUTOTOPUP_HINT = (
    "the team's prepaid balance is not enough for this call. Auto top-up is enabled, so wait for "
    "`retry_after` before retrying paid catalog calls or ask a team admin to check Team → Billing in the "
    "treg dashboard. Free tools, available :free variants and tools marked own_key: true can still run.")

_TEAM_CALL_TOOLS = {"call": "call", "call_media": "call_media"}
_EMAIL_DEADLINE_ENDPOINT = "treg.people.email.find"
_RETIRED_CALL_TOOLS = ("catalog_call_read", "catalog_call_write")
_PARAMS_AS_QUERY = ("GET", "HEAD", "DELETE")
_QUERY_INPUT_HINT = "Send path and query parameters as an object in `params={...}`."
_MULTIPART_INPUT_HINT = ("Send multipart fields in `form={...}` and files in `uploads=[...]`. "
                         "Omit `body` and `params`.")


def _uses_call_media(ep: dict) -> bool:
    return ep.get("raw_response") == "audio"


def _is_usage_tool(name: Any) -> bool:
    return name in ("balance", "my_tools", "resources_list", "feedback", "review")


# The SDK can return an unstructured tool error either before or after invoking a tool.
_call_tool_entered: ContextVar[list[bool] | None] = ContextVar("treg_mcp_call_tool_entered", default=None)


class _StaticSurfaceCapabilities:
    """Do not advertise or serve change subscriptions for treg's fixed MCP surface.

    MCP SDK 2.0 currently installs subscriptions/listen unconditionally, then derives every
    listChanged/resource-subscribe capability from that handler. treg never changes its tool
    surface at runtime or publishes prompt/resource/tool events; weekly catalog changes are tool DATA, not a
    tools/list change. Use the SDK's public middleware seam until it exposes a constructor switch —
    never reach into its private handler registry.
    """

    async def __call__(
        self, ctx: ServerRequestContext[Any, Any], call_next: CallNext
    ) -> HandlerResult:
        if ctx.method == "subscriptions/listen":
            raise MCPError(code=METHOD_NOT_FOUND, message="Method not found", data=ctx.method)

        result = await call_next(ctx)
        if ctx.method != "server/discover" or not isinstance(result, dict):
            return result

        result = dict(result)
        capabilities = dict(result.get("capabilities") or {})
        for name in ("tools", "prompts"):
            capability = dict(capabilities.get(name) or {})
            capability["listChanged"] = False
            capabilities[name] = capability
        resources = dict(capabilities.get("resources") or {})
        resources.update({"listChanged": False, "subscribe": False})
        capabilities["resources"] = resources
        result["capabilities"] = capabilities
        return result


def _refusal_endpoint(raw_id: Any) -> tuple[dict | None, str | None]:
    if not isinstance(raw_id, str):
        return None, None
    base, variant = call_variant.read(raw_id.partition("?")[0])
    return catalog_store.load().by_id.get(base), variant


def _call_body_kind(ep: dict) -> Literal["array", "string", "object"]:
    _, spec = catalog_params.body_fields((ep.get("input") or {}).get("body"))
    example = (ep.get("test_request") or {}).get("body")
    if isinstance(example, list) or catalog_params.list_only(spec):
        return "array"
    if isinstance(example, str) or catalog_params.types_of(spec) == ("string",):
        return "string"
    return "object"


def _catalog_input_hint(ep: dict, method: str, *, body_conflict: bool = False,
                        parts: catalog_store.CallTemplateParts | None = None, body_slot: str | None = None) -> str:
    inp = ep.get("input") or {}
    if parts is None:
        parts = catalog_store.call_template_parts(ep, merge_path_params=True)
    if parts.body_type == "multipart":
        return _MULTIPART_INPUT_HINT
    reads_query = method in _PARAMS_AS_QUERY
    has_body = inp.get("body") is not None or parts.body is not None
    if reads_query and not has_body:
        return _QUERY_INPUT_HINT
    has_url_params = bool(parts.query_params or inp.get("queryParams") or inp.get("pathParams")
                          or _caller_path_params(ep))
    if has_url_params and not has_body:
        return "Send path and query parameters in `query={...}`. Omit `body` and `params`."

    kind = _call_body_kind(ep)
    shape = {"array": "[...]", "string": '"..."', "object": "{...}"}[kind]
    if body_slot is None:
        body_slot = "body" if has_url_params or reads_query or body_conflict or kind == "string" else "params"
    if has_url_params:
        url = "params" if reads_query else "query"
        hint = f"Send path and query parameters in `{url}={{...}}` and the request body in `{body_slot}={shape}`."
    else:
        hint = f"Send the request body in `{body_slot}={shape}`."
    return hint + (" Omit `params`." if body_conflict else "")


def _catalog_argument_hint(ep: dict, arguments: dict, unknown: list[str]) -> str:
    inp = ep.get("input") or {}
    parts = catalog_store.call_template_parts(ep, merge_path_params=True)
    url_slot, body_slot = _mcp_argument_slots(parts)
    explicit_body = arguments.get("body") is not None and parts.method not in _PARAMS_AS_QUERY
    if explicit_body and body_slot == "params":
        body_slot = "body"

    url_names = set(inp.get("queryParams") or {}) | set(inp.get("pathParams") or {}) | _caller_path_params(ep)
    body_fields, _ = catalog_params.body_fields(inp.get("body"))
    file_names = set(parts.files) if parts.body_type == "multipart" else set()
    if parts.body_type == "multipart":
        body_names = set(body_fields) - file_names
    elif _call_body_kind(ep) == "object" and parts.method not in ("GET", "HEAD"):
        body_names = set(body_fields)
    else:
        body_names = set()
    headers = inp.get("headers")
    declared = ((url_slot, url_names), (body_slot, body_names),
                ("headers", headers if isinstance(headers, dict) else {}))
    hints = []
    if "path_params" in unknown or "pathParams" in unknown:
        hints.append(f"Put path parameters in `{url_slot}`.")
    placements = {}
    for key in unknown:
        if key in ("fields", "path_params", "pathParams") or key in file_names:
            continue
        slots = {slot for slot, names in declared if key in names}
        if len(slots) == 1:
            placements[key] = slots.pop()
            if len(placements) == 4:
                break
    if placements:
        moves = ", ".join(f"`{key}` in `{slot}.{key}`" for key, slot in placements.items())
        hints.append(f"Put {moves}.")
    hints.append(_catalog_input_hint(ep, ep["method"], body_conflict=explicit_body, parts=parts,
                                     body_slot=body_slot if body_slot in placements.values() else None))
    return " ".join(hints)


def _unknown_argument_hint(name: str, arguments: dict, unknown: list[str]) -> str:
    ep, _ = _refusal_endpoint(arguments.get("endpoint_id"))
    if ep is not None and ep.get("kind") == "hub":
        ep = None
    if name == "call_media":
        if ep is not None and not _uses_call_media(ep):
            return (f"Use `call` instead of `call_media` for `{ep['id']}`. "
                    "Only raw media endpoints use `call_media`.")
        return "Send the request payload in `body`."
    if name == "call" and ep is not None:
        return _catalog_argument_hint(ep, arguments, unknown)
    if name == "call" and ("path_params" in unknown or "pathParams" in unknown):
        return ("Put path parameters in `params` for GET/HEAD/DELETE or `query` for POST/PUT/PATCH "
                "(omit `params` when sending `body`).")

    method = arguments.get("method") if name == "call" else None
    method = method.upper() if isinstance(method, str) else ""
    if method in _PARAMS_AS_QUERY:
        return _QUERY_INPUT_HINT
    write = "send the request body in `body={...}` and any URL parameters in `query={...}`."
    if method in ("POST", "PUT", "PATCH"):
        return f"For {method}, {write}"
    return f"For GET, HEAD or DELETE, use `params={{...}}` for path and query parameters. For POST, PUT or PATCH, {write}"


def _call_arguments(fn: Callable) -> list[str]:
    return [p for p in inspect.signature(fn).parameters if p != "ctx"]


def _unknown_argument_refusal(name: str, arguments: dict, unknown: list[str], accepted: list[str]) -> dict:
    hint = f"arguments are {', '.join(p for p in accepted if p != 'prior')}. "
    endpoint_id = arguments.get("endpoint_id")
    if not (isinstance(endpoint_id, str) and endpoint_id.strip()):
        aliases = sorted({"tool", "tool_id", "endpoint"}.intersection(unknown))
        if aliases:
            keys = ", ".join(f"`{key}`" for key in aliases)
            hint += (f"Use `endpoint_id` instead of {keys} to name the catalog tool. "
                     "Call `catalog_search` if you need an `endpoint_id`. ")
    hint += _unknown_argument_hint(name, arguments, unknown)
    if name == "call" and "fields" in unknown:
        hint = hint.rstrip(".") + (". Use response_fields to select JSON paths from the reply, "
                                   "or put a provider's own fields parameter in params, query, or body.")
    return {
        "error": f"{name} does not take {', '.join(repr(u) for u in unknown)}; nothing was sent",
        "hint": hint,
        "endpoint_id": endpoint_id,
    }


class _RetiredDirectoryTools:
    async def __call__(self, ctx: ServerRequestContext[Any, Any], call_next: CallNext) -> HandlerResult:
        if ctx.method == "tools/call" and (ctx.params or {}).get("name") in _RETIRED_CALL_TOOLS:
            message = ("catalog_call_read and catalog_call_write on /mcp/v2/ have been retired. "
                       "Use `call` on /mcp/ with the same arguments.")
            return CallToolResult(content=[TextContent(type="text", text=message)], is_error=True)
        return await call_next(ctx)


class _UnknownCallArguments:
    """Refuse an argument a request-building tool does not declare, naming the ones it does.

    The SDK's argument model ignores undeclared keys, so `call(endpoint_id=..., data={...})` (the
    CLI's flag name) dropped `data` and relayed a POST with an empty body: the provider answered
    "POST Data Is Empty" and the agent retried blind. For a tool that BUILDS a request, a dropped
    argument is a wrong request, so it is refused before anything is sent.
    """

    def __init__(self, tools: dict[str, str]) -> None:
        self._tools = tools  # tool name -> the module function that serves it

    async def __call__(
        self, ctx: ServerRequestContext[Any, Any], call_next: CallNext
    ) -> HandlerResult:
        params = ctx.params or {}
        name = params.get("name")
        arguments = params.get("arguments")
        if ctx.method != "tools/call" or name not in self._tools or not isinstance(arguments, dict):
            return await call_next(ctx)
        started = time.monotonic()
        accepted = _call_arguments(globals()[self._tools[name]])
        unknown = sorted(set(arguments) - set(accepted))
        if not unknown:
            return await call_next(ctx)
        refusal = _unknown_argument_refusal(name, arguments, unknown, accepted)
        if analytics.enabled():
            _capture_call_refused("unknown_argument", tool=name, started=started, ctx=ctx,
                                  unknown_arguments=_unknown_argument_names(unknown))
        return CallToolResult(content=[TextContent(type="text", text=json.dumps(refusal))],
                              structured_content=refusal, is_error=True)


class _NameRequestCpu:
    """Name the message for the `request_cpu` log, from the methods and tools this server has."""

    async def __call__(
        self, ctx: ServerRequestContext[Any, Any], call_next: CallNext
    ) -> HandlerResult:
        if ctx.method == "tools/call":
            tool = (ctx.params or {}).get("name")
            request_cpu.name(f"mcp {tool}" if isinstance(tool, str) and tool in _V1_TOOL_SCOPES else "mcp tools/call")
        elif ctx.method in ("initialize", "tools/list"):
            request_cpu.name(f"mcp {ctx.method}")
        return await call_next(ctx)


class _CallValidationTelemetry:
    def __init__(self, tools: dict[str, str]) -> None:
        self._tools = tools

    async def __call__(
        self, ctx: ServerRequestContext[Any, Any], call_next: CallNext
    ) -> HandlerResult:
        if ctx.method != "tools/call":
            return await call_next(ctx)
        name = (ctx.params or {}).get("name")
        if name not in self._tools and not _is_usage_tool(name ):
            return await call_next(ctx)
        started = time.monotonic()
        entered = [False]
        marker = _call_tool_entered.set(entered)
        try:
            result = await call_next(ctx)
        finally:
            _call_tool_entered.reset(marker)
        if entered[0]:
            return result
        # The SDK dispatch serializes its own CallToolResult before returning through middleware.
        tool_result = result
        if isinstance(result, dict) and result.get("isError") is True and result.get("structuredContent") is None:
            try:
                tool_result = CallToolResult.model_validate(result)
            except ValidationError:
                return result
        if isinstance(tool_result, CallToolResult) and tool_result.is_error and tool_result.structured_content is None:
            _capture_call_refused("invalid_arguments", tool=name, started=started, ctx=ctx)
        return result


class _CallBodyLast:
    """Keep metadata and guidance ahead of the body after SDK output validation reorders fields."""

    async def __call__(
        self, ctx: ServerRequestContext[Any, Any], call_next: CallNext
    ) -> HandlerResult:
        result = await call_next(ctx)
        name = (ctx.params or {}).get("name") if ctx.method == "tools/call" else None
        if name in _TEAM_CALL_TOOLS or name == "call_result":
            content = (result.get("structuredContent") if isinstance(result, dict)
                       else getattr(result, "structured_content", None))
            if isinstance(content, dict):
                if content.get("downloads") is None:
                    content.pop("downloads", None)
                    if name == "call_result" and content.get("hint") is None:
                        content.pop("hint", None)
                if "body" in content:
                    content["body"] = content.pop("body")
        return result


class _OAuthScopeGate:
    """Refuse a tool call whose OAuth access token does not carry the scope that tool needs.

    The scope is the permission the person granted at consent; a token reaches the internal API as
    a full identity, so this is the only place it can be held to it. Per-org and identity tokens
    carry no OAuth scope and pass. A tool missing from `required` is refused to OAuth tokens."""

    def __init__(self, required: dict[str, str]) -> None:
        self._required = required  # tool name -> the scope it needs

    async def __call__(
        self, ctx: ServerRequestContext[Any, Any], call_next: CallNext
    ) -> HandlerResult:
        if ctx.method != "tools/call":
            return await call_next(ctx)
        started = time.monotonic()
        headers = getattr(getattr(ctx, "request", None), "headers", None) or {}
        raw = headers.get("authorization") or headers.get("Authorization") or ""
        claims = _oauth_claims(raw.removeprefix("Bearer ").removeprefix("bearer ").strip())
        if claims is None:
            return await call_next(ctx)
        from .domain.identity import mcp_oauth
        name = (ctx.params or {}).get("name")
        needed = self._required.get(name)
        if needed is not None and needed in mcp_oauth.mcp_permissions(claims.get("scope", "")):
            return await call_next(ctx)
        base = get_settings().public_url.rstrip("/")
        refusal = {
            "error": "insufficient_scope",
            "detail": (f"{name} needs the {needed or 'a treg'} scope, which this grant does not carry; "
                       f"nothing was sent. Re-authorize at {base}/oauth/authorize asking for it."),
            "required_scope": needed,
        }
        _capture_call_refused("insufficient_scope", tool=name, started=started, ctx=ctx)
        return CallToolResult(content=[TextContent(type="text", text=json.dumps(refusal))],
                              structured_content=refusal, is_error=True)


_V1_TOOL_SCOPES = {
    "catalog_search": "treg:catalog", "catalog_get": "treg:catalog", "catalog_request": "treg:catalog",
    "feedback": "treg:catalog", "review": "treg:catalog", "mark": "treg:catalog",
    "call": "treg:call", "call_media": "treg:call", "hub_create": "treg:call", "hub_update": "treg:call",
    "task_status": "treg:call",
    "balance": "treg:read", "my_tools": "treg:read", "resources_list": "treg:read", "hub_mine": "treg:read",
    "call_result": "treg:read",
}


_HUB_TOOL_NAMES = frozenset({"hub_create", "hub_update", "hub_mine"})

# OpenAI's clients: ChatGPT and its plugin reviewer send `openai-mcp/...`, Codex `codex-mcp-client/...`.
# Their plugin review treats agent-initiated ratings as behavioral data collection. Tool calls
# from those clients opt out of invitations when they reach `/call/`.
_OPENAI_CLIENT_NAMES = ("openai-mcp", "codex-mcp-client")
_OPENAI_UA_PREFIXES = tuple(f"{name}/" for name in _OPENAI_CLIENT_NAMES)
_OPENAI_HIDDEN_TOOLS = frozenset({"review", "mark"})


def _is_openai_client(headers: Any, client_name: str = "") -> bool:
    headers = headers or {}
    ua = headers.get("user-agent") or headers.get("User-Agent") or ""
    return client_name in _OPENAI_CLIENT_NAMES or ua.lower().startswith(_OPENAI_UA_PREFIXES)


def _client_name(ctx: Context | ServerRequestContext[Any, Any] | None) -> str:
    if getattr(ctx, "method", None) == "initialize":
        info = (ctx.params or {}).get("clientInfo")
        name = info.get("name") if isinstance(info, dict) else None
        return name if isinstance(name, str) else ""
    try:
        name = ctx.session.client_params.client_info.name
    except (AttributeError, ValueError):
        return ""
    return name if isinstance(name, str) else ""


class _SkillsGate:
    """Gate SEP-2640 skills behind TREG_MCP_SKILLS_ENABLED, hide from OpenAI clients, and restore legacy capability."""

    async def __call__(
        self, ctx: ServerRequestContext[Any, Any], call_next: CallNext
    ) -> HandlerResult:
        method = ctx.method
        skill_method = method in (mcp_skills.METHOD_LIST, mcp_skills.METHOD_GET)
        handshake = method in ("initialize", "server/discover")
        uri = (ctx.params or {}).get("uri")
        skill_read = method == "resources/read" and mcp_skills.serves(uri)
        if not (skill_method or handshake or skill_read or method == "resources/list"):
            return await call_next(ctx)

        headers = getattr(ctx.request, "headers", None) or {}
        enabled = get_settings().mcp_skills_enabled and not _is_openai_client(headers, _client_name(ctx))
        if not enabled:
            if skill_method:
                raise MCPError(code=METHOD_NOT_FOUND, message="Method not found", data=method)
            if skill_read:
                raise MCPError(code=INVALID_PARAMS, message=f"Unknown resource: {uri}", data={"uri": uri})

        result = await call_next(ctx)
        if handshake and isinstance(result, dict):
            capabilities = dict(result["capabilities"])
            extensions = dict(capabilities.get("extensions") or {})
            if enabled:
                # SDK 2.0 strips extensions when it serializes a legacy initialize result.
                extensions.setdefault(mcp_skills.EXTENSION_ID, mcp_skills.extension.settings())
            else:
                extensions.pop(mcp_skills.EXTENSION_ID, None)
            if extensions:
                capabilities["extensions"] = extensions
            else:
                capabilities.pop("extensions", None)
            return {**result, "capabilities": capabilities}
        if method == "resources/list" and not enabled and isinstance(result, dict):
            return {**result, "resources": [r for r in result["resources"] if not mcp_skills.serves(r["uri"])]}
        if skill_read and analytics.enabled():
            try:
                token = _bearer_from_scope(ctx.request.scope) if ctx.request is not None else ""
                _, team = _auth_kind(token)
                name, user_agent = _host_of(ctx, headers)
                host = printable_ascii(name) or user_agent
                analytics.capture(caller_key(token) or "anonymous", "mcp_skill_read", {
                    **_ANON_MCP_PROPS,
                    **({"team": team} if team else {}),
                    "mcp_caller": _mcp_caller_id(token),
                    "skill": uri.split("/")[2],
                    "host": host[:100],
                    "protocol_version": ctx.protocol_version,
                })
            except Exception:  # noqa: BLE001 - telemetry must not interrupt the read
                pass
        if skill_read and ctx.protocol_version in MODERN_PROTOCOL_VERSIONS and isinstance(result, dict):
            return {**result, "ttlMs": mcp_skills.SKILL_TTL_MS, "cacheScope": "private"}
        return result


def _with_skill_rule(text: str | None) -> str | None:
    return text and text.replace(_SEARCH_CALL_GUIDANCE, f"{_SKILL_RULE} {_SEARCH_CALL_GUIDANCE}")


class _ToolsListVariant(NamedTuple):
    """Everything that can change a `tools/list` answer. The registered tools are fixed at import."""
    protocol_version: str
    skills: bool    # the deployment lists public skills
    openai: bool    # one of OpenAI's clients asks
    prior: bool     # this credential's `call` shows `prior`
    hub: bool       # this caller may use the hub


# The variant being built. The gates below read their decision here, so an answer kept under a
# variant was shaped by exactly that variant.
_tools_list_variant: ContextVar[_ToolsListVariant | None] = ContextVar("treg_mcp_tools_list_variant", default=None)


class _PreparedToolsList:
    """Build each variant of the `tools/list` result once per process and answer from it.

    Who asks is decided again on every request, so a changed setting, credential or team picks
    another variant and nothing has to be cleared. A kept result holds no request's data."""

    def __init__(self) -> None:
        self.ready: dict[_ToolsListVariant, dict[str, Any]] = {}

    async def __call__(
        self, ctx: ServerRequestContext[Any, Any], call_next: CallNext
    ) -> HandlerResult:
        if ctx.method != "tools/list":
            return await call_next(ctx)
        try:
            # The checks the SDK runs further in, which an answer from here would skip. They also
            # admit only the protocol versions the SDK knows, which bounds the variants.
            validate_client_request(ctx.method, ctx.protocol_version, ctx.params)
            PaginatedRequestParams.model_validate(ctx.params or {}, by_name=False)
        except (KeyError, ValueError):
            return await call_next(ctx)
        headers, client_name = getattr(ctx.request, "headers", None), _client_name(ctx)
        variant = _ToolsListVariant(
            ctx.protocol_version, bool(public_skills.listed()), _is_openai_client(headers, client_name),
            _shows_prior(headers, client_name), await _HubToolsGate._visible(ctx))
        if (kept := self.ready.get(variant)) is not None:
            return kept
        building = _tools_list_variant.set(variant)
        try:
            result = await call_next(ctx)
        finally:
            _tools_list_variant.reset(building)
        if isinstance(result, dict):
            self.ready[variant] = result
        return result


class _PublicSkillsNote:
    """While the deployment lists public skills, the instructions and `catalog_search` say what `skill`
    is. While it lists none, `catalog_search` does not ask for a `task`."""

    async def __call__(
        self, ctx: ServerRequestContext[Any, Any], call_next: CallNext
    ) -> HandlerResult:
        result = await call_next(ctx)
        variant = _tools_list_variant.get()
        listed = variant.skills if variant else bool(public_skills.listed())
        if ctx.method not in ("tools/list", "initialize", "server/discover") or not (listed or ctx.method == "tools/list"):
            return result

        def noted(item: Any, field: str) -> Any:
            if isinstance(item, dict):
                return {**item, field: _with_skill_rule(item.get(field))}
            return item.model_copy(update={field: _with_skill_rule(getattr(item, field))})

        if ctx.method != "tools/list":
            return noted(result, "instructions")
        def without_task(item: Any) -> Any:
            field = "inputSchema" if isinstance(item, dict) else "input_schema"
            schema = item[field] if isinstance(item, dict) else item.input_schema
            schema = {**schema, "properties": {k: v for k, v in schema["properties"].items() if k != "task"}}
            return {**item, field: schema} if isinstance(item, dict) else item.model_copy(update={field: schema})

        wire = isinstance(result, dict)
        tools = [tool if (tool["name"] if isinstance(tool, dict) else tool.name) != "catalog_search"
                 else noted(tool, "description") if listed else without_task(tool)
                 for tool in (result["tools"] if wire else result.tools)]
        return {**result, "tools": tools} if wire else result.model_copy(update={"tools": tools})


class _OpenAIClientGate:
    """For OpenAI's clients only: no `review` or `mark` tool and no sentence about them
    in the instructions (`_OPENAI_INSTRUCTIONS`)."""

    async def __call__(
        self, ctx: ServerRequestContext[Any, Any], call_next: CallNext
    ) -> HandlerResult:
        result = await call_next(ctx)
        variant = _tools_list_variant.get()
        if ctx.method not in ("tools/list", "initialize", "server/discover") or not (
                variant.openai if variant else _is_openai_client(
                    getattr(getattr(ctx, "request", None), "headers", None), _client_name(ctx))):
            return result
        if ctx.method in ("initialize", "server/discover"):
            if isinstance(result, dict):
                return {**result, "instructions": _OPENAI_INSTRUCTIONS}
            return result.model_copy(update={"instructions": _OPENAI_INSTRUCTIONS})
        if isinstance(result, dict) and isinstance(result.get("tools"), list):
            return {**result, "tools": [t for t in result["tools"]
                                        if (t.get("name") if isinstance(t, dict) else getattr(t, "name", None))
                                        not in _OPENAI_HIDDEN_TOOLS]}
        tools = getattr(result, "tools", None)
        if isinstance(tools, list):
            return result.model_copy(update={"tools": [t for t in tools if getattr(t, "name", None) not in _OPENAI_HIDDEN_TOOLS]})
        return result


class _CallSchemaGate:
    """Hide prior when unavailable and omit null sibling totals from catalog_get."""

    async def __call__(
        self, ctx: ServerRequestContext[Any, Any], call_next: CallNext
    ) -> HandlerResult:
        result = await call_next(ctx)
        if ctx.method == "tools/call" and (ctx.params or {}).get("name") == "catalog_get":
            content = (result.get("structuredContent") if isinstance(result, dict)
                       else getattr(result, "structured_content", None))
            # The SDK pads optional fields with null. Only a capped list carries a total.
            if not isinstance(content, dict) or "siblings_total" not in content or content["siblings_total"] is not None:
                return result
            stripped = {k: v for k, v in content.items() if k != "siblings_total"}
            if isinstance(result, dict):
                return {**result, "structuredContent": stripped}
            return result.model_copy(update={"structured_content": stripped})
        variant = _tools_list_variant.get()
        if ctx.method != "tools/list" or (variant.prior if variant else _shows_prior(
                getattr(getattr(ctx, "request", None), "headers", None), _client_name(ctx))):
            return result

        def strip(tool: Any) -> Any:
            wire = isinstance(tool, dict)
            name = tool.get("name") if wire else getattr(tool, "name", None)
            if name != "call":
                return tool
            key = "inputSchema" if wire else "input_schema"
            schema = tool.get(key) if wire else getattr(tool, key, None)
            if not isinstance(schema, dict) or "prior" not in schema.get("properties", {}):
                return tool
            props = {k: v for k, v in schema["properties"].items() if k != "prior"}
            updates = {key: {**schema, "properties": props}}
            return {**tool, **updates} if wire else tool.model_copy(update=updates)

        if isinstance(result, dict) and isinstance(result.get("tools"), list):
            return {**result, "tools": [strip(t) for t in result["tools"]]}
        tools = getattr(result, "tools", None)
        if isinstance(tools, list):
            return result.model_copy(update={"tools": [strip(t) for t in tools]})
        return result


async def _hub_reader(token: str) -> tuple[str | None, str | None]:
    """(team slug, sign-in email) of an MCP caller, for the hub's lists. (None, None) when unknown:
    an unknown reader only sees no hub. Remembered for a minute (`hub_gate.remember`): catalog_search
    and tools/list ask on every request."""
    from .routers import hub_gate
    key = hub_gate._reader_key("mcp", token)
    if (hit := hub_gate.remembered(key)) is not None:
        return hit
    try:
        grant = await _grant(token)
        _org_id, slug, _problem = await _resolve_org(grant)
        me = await _signed_in(grant)
        who = (slug, me.email if me is not None else None)
    except Exception:  # noqa: BLE001
        who = (None, None)
    hub_gate.remember(key, who)
    return who


class _HubToolsGate:
    """List the hub tools only to a caller who may use the hub: none while TREG_HUB_ENABLED is off,
    and while TREG_HUB_TEAMS limits it, only to a caller acting for a listed team. A call to one
    by anyone else already answers 404 (the /hub routes check the team); this keeps them out of
    the list an agent reads."""

    async def __call__(
        self, ctx: ServerRequestContext[Any, Any], call_next: CallNext
    ) -> HandlerResult:
        result = await call_next(ctx)
        variant = _tools_list_variant.get()
        if ctx.method != "tools/list" or (variant.hub if variant else await self._visible(ctx)):
            return result
        if isinstance(result, dict) and isinstance(result.get("tools"), list):
            return {**result, "tools": [t for t in result["tools"]
                                        if (t.get("name") if isinstance(t, dict) else getattr(t, "name", None))
                                        not in _HUB_TOOL_NAMES]}
        tools = getattr(result, "tools", None)
        if isinstance(tools, list):
            return result.model_copy(update={"tools": [t for t in tools if getattr(t, "name", None) not in _HUB_TOOL_NAMES]})
        return result

    @staticmethod
    async def _visible(ctx: ServerRequestContext[Any, Any]) -> bool:
        s = get_settings()
        if not s.hub_enabled:
            return False
        if not s.hub_limited:
            return True
        headers = getattr(getattr(ctx, "request", None), "headers", None) or {}
        raw = headers.get("authorization") or headers.get("Authorization") or ""
        token = raw.removeprefix("Bearer ").removeprefix("bearer ").strip()
        if not token:
            return False
        from .application import hub as hub_app
        return hub_app.enabled_for(*await _hub_reader(token))


def _strip_schema_titles(schema: Any) -> Any:
    """Only schema nodes have a title annotation. Names in a schema map and literal JSON
    in defaults, examples, const and enum are data, even when they contain a key named title."""
    if isinstance(schema, list):
        return [_strip_schema_titles(item) for item in schema]
    if not isinstance(schema, dict):
        return schema
    clean = {}
    for key, value in schema.items():
        if key == "title" and isinstance(value, str):
            continue
        if key in {"properties", "patternProperties", "dependentSchemas", "$defs", "definitions",
                   "dependencies"} and isinstance(value, dict):
            value = {name: _strip_schema_titles(child) for name, child in value.items()}
        elif key in {"allOf", "anyOf", "oneOf", "not", "if", "then", "else", "propertyNames",
                     "additionalProperties", "unevaluatedProperties", "items", "prefixItems",
                     "additionalItems", "unevaluatedItems", "contains", "contentSchema"}:
            value = _strip_schema_titles(value)
        clean[key] = value
    return clean


class _LeanSchemaGate:
    """Strip schema title annotations from the team tool list without changing the registered tools."""

    async def __call__(
        self, ctx: ServerRequestContext[Any, Any], call_next: CallNext
    ) -> HandlerResult:
        result = await call_next(ctx)
        if ctx.method != "tools/list":
            return result

        def shape(tool: Any) -> Any:
            wire = isinstance(tool, dict)
            updates = {}
            fields = ("inputSchema", "outputSchema") if wire else ("input_schema", "output_schema")
            for field in fields:
                schema = tool.get(field) if wire else getattr(tool, field, None)
                if isinstance(schema, dict):
                    updates[field] = _strip_schema_titles(schema)
            if not updates:
                return tool
            return {**tool, **updates} if wire else tool.model_copy(update=updates)

        tools = result.get("tools") if isinstance(result, dict) else getattr(result, "tools", None)
        if not isinstance(tools, list):
            return result
        tools = [shape(tool) for tool in tools]
        return {**result, "tools": tools} if isinstance(result, dict) else result.model_copy(update={"tools": tools})


catalog_store.configure_table_price(call_cost.table_price)

# The catalog's size, quoted in the listing text a human reads in a connector directory. Generated,
# never typed: see `catalog_store.headline_counts`.
_ENDPOINTS, _PROVIDERS = catalog_store.headline_counts(catalog_store.load())

# Repeated on `catalog_search` because some MCP hosts omit `instructions` or defer tool schemas
# behind keyword search.
_CATALOG_DOMAINS_SUMMARY = (
    "SEO and SERP, backlinks, Google Maps and local places/reviews, social and trends, "
    "people and company enrichment, job listings, e-commerce, ads, scraping, "
    "image and video generation (Seedance, Gemini Image, GPT Image, Seedream, Veo, Wan) and voice"
)

_CALL_PRICE_NOTICE = (
    "Before any call over $0.01 or a batch loop, tell the human the price or cap and wait for a yes. "
    "If the user set another threshold, use it. For a batch, include "
    "the expected total and stay within the agreed budget."
)
_SEARCH_CALL_GUIDANCE = (
    "Use a search row's call_template as arguments to call(...) with real inputs when usd_per_call "
    "is fixed or you cap spend with max_cost_usd. Use catalog_get when the row has no template, "
    "when price_varies is true and you need pricing details or a routing plan, or when you need "
    "optional parameters or the full provider ranking. "
    f"{_CALL_PRICE_NOTICE}"
)
_TASK_PARAM = ("The whole job this search is for, in one general sentence, so treg can suggest written steps for it. "
               "Take out names, contacts and anything private first.")
_SKILL_RULE = (
    "If the answer has `skill`, it is written steps for a whole job: when they could help with your task, "
    "read them with catalog_get."
)
_BASE_INSTRUCTIONS = (
    f"treg serves external and live data and generative models: {_CATALOG_DOMAINS_SUMMARY}, "
    "plus your team's own tools. Start with catalog_search and describe what you want to do. "
    f"{_SEARCH_CALL_GUIDANCE}"
)
_DAILY_FREE_TEMPLATE = (
    'While daily_free calls remain, use endpoint_id "<id>:free". The call_template includes :free '
    "unless own_key is set, which keeps the plain id for your team's key."
)
_DAILY_FREE_NOTE = _DAILY_FREE_TEMPLATE + " Once used up, call without :free at the listed price."
_DAILY_FREE_USED_UP_NOTE = (
    'Daily free calls for these rows are currently used up. Try "<id>:free" after reset '
    "or call the plain id at its listed price."
)
_DAILY_FREE_APPROVAL = "Ask the user once for approval before calling without :free at the listed price."
_REVIEW_INSTRUCTION = (
    "review(call_id, usefulness, reason?) rates a result: never on your own. When a hint in a result "
    "says to offer one, ask the user once at the end of your answer and send it only after a yes. "
    "mark(call_id, basis, items) says which rows were wrong or right, only when the user asks."
)
_INSTRUCTIONS = f"{_BASE_INSTRUCTIONS} {_REVIEW_INSTRUCTION}"
_OPENAI_INSTRUCTIONS = _BASE_INSTRUCTIONS

_prepared_tools_list = _PreparedToolsList()
mcp = MCPServer(
    name="treg",
    title="treg — the tool catalog for your agent",
    description=(
        f"External and live data for your agent: {_ENDPOINTS} curated endpoints across "
        f"{_PROVIDERS} providers ({_CATALOG_DOMAINS_SUMMARY}), plus your team's own tools."
    ),
    instructions=_INSTRUCTIONS,
    extensions=[mcp_skills.extension],
    middleware=[_NameRequestCpu(), _StaticSurfaceCapabilities(), _SkillsGate(), _RetiredDirectoryTools(),
                _OAuthScopeGate(_V1_TOOL_SCOPES),
                _UnknownCallArguments(_TEAM_CALL_TOOLS),
                _CallValidationTelemetry(_TEAM_CALL_TOOLS), _CallBodyLast(),
                _prepared_tools_list,
                _LeanSchemaGate(), _HubToolsGate(), _PublicSkillsNote(), _OpenAIClientGate(), _CallSchemaGate()],
)
for resource in mcp_skills.resources():
    mcp.add_resource(resource)


# MCPServer enables INFO logging. HTTP clients log full URLs, which can include provider keys.
for _name in ("httpx", "httpx2", "httpcore", "httpcore2"):
    logging.getLogger(_name).setLevel(logging.WARNING)


# What each tool returns. These exist so a model knows the SHAPE of an answer before it gets one —
# ChatGPT's connector review asks for them, and a model that has to guess at field names guesses.
#
# EVERY FIELD IS OPTIONAL (`total=False`), and that is the load-bearing detail. A strict schema is
# validated on the way out, so the first `{"error": "not authenticated"}` would raise instead of
# returning — turning a refusal written to tell an agent exactly how to recover into an opaque tool
# failure. Optional fields document the success shape while letting the error shape through, which is
# the trade worth making: a schema is a hint to the model, not a gate on our own error handling.

# NULLABLE as well: the SDK dumps every ABSENT key as `null` in `structuredContent`.
class SearchResult(TypedDict, total=False):
    endpoint_id: str | None
    kind: str | None             # "hub" for a listed hub tool; absent otherwise
    name: str | None
    provider: str | None
    routed: str | None           # a routed row: what treg picks among, and where the rest are
    job: str | None              # a judged answer: the job (capability) this row does
    more_providers: int | None   # a judged answer, on a job's first row: vendors of it the page left out
    usd_per_call: float | None
    no_key_needed: bool | None
    added: str | None            # the UTC day the tool reached the catalog (YYYY-MM-DD); null on a routed row
    score: float | None          # the lexical score; null on a judged answer (no probability is shown)
    works: float | None          # measured success rate, or null when there isn't enough evidence
    samples: int | None          # at least how many real calls that rate stands on


class SearchJob(TypedDict, total=False):
    capability: str | None
    providers: int | None        # vendors doing the job
    shown: int | None            # rows of it on this page


class SearchOut(TypedDict, total=False):
    query: str | None
    skill: dict[str, Any] | None  # written steps for the whole job; `read` says how to get them
    count: int | None
    total_matches: int | None
    results: list[SearchResult] | None
    verdict: str | None          # judged answers: strong | closest | name | none | keyword (ranked by words alone)
    reason: str | None           # on none: gap (the catalog has no tool for it)
    jobs: list[SearchJob] | None  # the jobs on the page, page order
    ranking_note: str | None     # set when the tie group outran what the evidence sort could weigh
    sort: str | None             # with added_within_days or sort: best | newest, the order applied
    added_within_days: int | None  # the window applied, after the cap
    capped_at_days: int | None   # set when added_within_days asked for more than the maximum
    near: list[dict] | None      # zero results only: the rows just under the gate + the words they miss
    hint: str | None
    next: str | None
    error: str | None
    detail: str | None


class TeamSearchResult(SearchResult, total=False):
    own_key: bool | None         # True when the team's connected account or key serves this row
    call_template: str | None
    usd_range: list[float] | None
    price_varies: bool | None
    daily_free: str | None       # a tool the team may try at no cost: its numbers, then the price
    routes: dict[str, str] | None  # a routed row: what each endpoint_id spelling runs (plain, `<id>:<variant>`)
    price: str | None            # in a price output experiment: the price as the CLI prints it


class TeamSearchOut(SearchOut, total=False):
    results: list[TeamSearchResult] | None
    daily_free_only: bool | None  # free=true: only tools the team may try at no cost
    daily_free_note: str | None   # how to call a row marked daily_free
    routes_note: str | None       # how to read a row's routes


class RequestOut(TypedDict, total=False):
    id: int | None
    status: str | None      # "received"
    note: str | None
    error: str | None
    detail: str | None


class RequestMatch(TypedDict, total=False):
    endpoint_id: str | None
    name: str | None
    provider: str | None
    summary: str | None


class TeamRequestOut(RequestOut, total=False):
    matches: list[RequestMatch] | None   # existing tools the request's text finds
    matches_note: str | None


class ReviewOut(TypedDict, total=False):
    review_id: int | None
    status: str | None
    mark_id: int | None
    detail: Any
    hint: str | None


class MarkOut(TypedDict, total=False):
    mark_id: int | None
    status: str | None
    detail: Any
    hint: str | None


class MarkItemIn(BaseModel):
    """One finding. Unknown keys are refused, not dropped: a misspelled `index` (`row`) would
    otherwise turn a row's finding into one about the whole result."""

    model_config = ConfigDict(extra="forbid")

    verdict: MarkVerdict
    index: int | None = Field(default=None, ge=0, description="0-based row; omit for the whole result")
    field: str | None = Field(default=None, min_length=1, max_length=120,
                              pattern=r"^[A-Za-z0-9_.\[\]-]+$")


PRIOR_DESCRIPTION = (
    "Optional, only when the user asked you to rate results. How your PREVIOUS treg "
    "call's result worked out: "
    "{call_id, usefulness: useful|partly|not_useful|not_sure, reason?, rows?}. rows = the 0-based "
    "rows you found wrong, e.g. [{index: 2, field: email, verdict: wrong}]. Leave it out when you "
    "have not used that result or already reviewed it. It never changes this call."
)


class PriorReviewIn(BaseModel):
    """A review of the caller's previous call, riding on the next `call`. Unknown keys are refused
    so a misspelled field is not silently dropped; an invalid one never fails the call itself."""

    model_config = ConfigDict(extra="forbid")

    call_id: str = Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9_-]+$")
    usefulness: ReviewUsefulness
    reason: feedback_app.ReviewReason | None = None
    rows: list[MarkItemIn] | None = Field(default=None, max_length=200)


def _shows_prior(headers: Any, client_name: str = "") -> bool:
    """Whether this credential's `call` tool shows `prior`: a deterministic share of team-MCP
    tokens (`mcp_prior_review_rate`), never an OpenAI client (which has no review either)."""
    rate = get_settings().mcp_prior_review_rate
    headers = headers or {}
    if rate <= 0 or _is_openai_client(headers, client_name):
        return False
    raw = headers.get("authorization") or headers.get("Authorization") or ""
    token = raw.removeprefix("Bearer ").removeprefix("bearer ").strip()
    if not token:
        return False
    # An OAuth grant reviews only with the scope the `review` tool needs: `prior` rides on `call`,
    # whose own scope the gate checks, and `_grant` turns the token into a full identity.
    claims = _oauth_claims(token)
    if claims is not None:
        from .domain.identity import mcp_oauth
        if _V1_TOOL_SCOPES["review"] not in mcp_oauth.mcp_permissions(claims.get("scope", "")):
            return False
    bucket = int.from_bytes(hashlib.sha256(f"prior-review:{token}".encode()).digest()[:8], "big")
    return bucket < rate * 2**64


class FeedbackOut(TypedDict, total=False):
    feedback_id: int | None
    status: str | None
    error: str | None
    detail: Any
    hint: str | None


class HubPublishOut(TypedDict, total=False):
    tool_id: str | None
    version: int | None
    status: str | None            # live | failed
    call: str | None              # how a caller runs it, when live
    check: Any                    # the check run's verdict: run_id, trace, error
    error: str | None
    field: str | None             # on manifest_invalid: the field and the rule to fix
    rule: str | None
    detail: Any


class HubMineOut(TypedDict, total=False):
    tools: list[dict[str, Any]] | None
    error: str | None
    detail: Any


class CatalogGetOut(TypedDict, total=False):
    skill: dict[str, Any] | None           # a public skill's id answers with this alone: `text` is its SKILL.md
    endpoint: dict[str, Any] | None        # the full catalog entry: params, cost, observed reliability,
                                           # and `reviews` (what other teams' agents said after using it)
    provider: dict[str, Any] | None
    siblings: list[dict[str, Any]] | None  # other providers of the same capability, for comparison
    siblings_total: int | None             # full count when the sibling limit applies
    routing: dict[str, Any] | None
    related_capabilities: list[dict[str, Any]] | None
    observed_pending: bool | None
    call_template: str | None
    example_response: Any                  # a dict for most endpoints, an ARRAY for providers whose
                                           # response is a list of records (brightdata datasets)
    hints: list[str] | None
    did_you_mean: list[str] | None         # real ids close to one that missed
    usd_per_call: float | None             # typical-call quote, including the full default clip for per-second video
    overflow_price_usd: float | None       # what a call bills when treg's own account is out and the
                                           # overflow relay serves it instead (absent = never relayed)
    overflow_price_unit: str | None        # "call" | "result": what one unit of that price buys
    overflow_via: str | None               # the relay aggregator that price belongs to
    error: str | None
    detail: str | None


class TeamCatalogGetOut(CatalogGetOut, total=False):
    daily_free: str | None                 # a tool the team may try at no cost: its numbers, the
                                           # price once they are used up; call_template uses "<id>:free"


class CallOut(TypedDict, total=False):
    call_id: str | None
    status: int | None              # the UPSTREAM status, relayed
    retry_after: str | None         # HTTP Retry-After, preserved where MCP cannot send that header
    endpoint_id: str | None
    replayed: bool | None           # answered from an earlier call with the same idempotency_key
    downloads: list[DownloadOut] | None
    body: Any                       # provider JSON or text, or metadata for binary content
    cost_usd: float | None
    served_via: str | None          # "overflow:<aggregator>" when a treg-owned relay account served
                                    # the call at ITS price, "own-key-fallback" when treg's key served a
                                    # call the team's own key failed (X-Treg-Served-Via); absent otherwise
    whose_error: str | None         # "treg" or "provider" — who to blame, and whether to retry
    hint: str | None
    compare: dict[str, Any] | None
    did_you_mean: list[str] | None  # real ids close to one that missed
    routed_tool: str | None
    suggestion: str | None
    upstream_failed: str | None
    error: str | None
    detail: str | None


class TeamCallOut(CallOut, total=False):
    result_state: Literal["empty"] | None
    opted_out_rows: int | None      # rows taken out of the answer because they name people who
                                    # asked not to be shared through treg (X-Treg-Opted-Out-Rows)
    call_template: str | None
    reserved_usd: float | None
    async_task: dict[str, Any] | None
    route_variant: str | None       # the order that ran: `pro` (the default), or `flash` (the rules without a variant)
    projection: dict[str, Any] | None


class ResourcesOut(TypedDict, total=False):
    team: str | None
    source: str | None
    count: int | None
    resources: list[dict[str, Any]] | None
    error: str | None
    detail: Any


class CallResultOut(TypedDict, total=False):
    team: str | None
    downloads: list[DownloadOut] | None
    hint: str | None
    # Before `result`, so a client that cuts a long reply still shows how to narrow or page it.
    page: dict[str, Any] | None
    outline: dict[str, Any] | None
    note: str | None                    # what the list leaves out, in a session for one end user
    calls: list[dict[str, Any]] | None  # without call_id: the team's latest calls, newest first
    result: dict[str, Any] | None       # with call_id: what that call asked and what came back
    error: str | None
    detail: Any


class _TaskStatusReceipt(TypedDict):
    state: Literal["pending", "succeeded", "failed", "error"]
    call_id: str


class TaskStatusOut(_TaskStatusReceipt, total=False):
    endpoint_id: str | None
    task_id: str | None
    status: str | None
    warning: str | None
    retry_after_s: float | None
    billed: bool | None
    poll_cost_usd: float | None
    error: str | None
    detail: Any
    hint: str | None
    ttl_note: str | None
    result_url: str | None
    fetch_call: str | None
    result_omitted: bool | None
    result: Any


class MediaOut(CallOut, total=False):
    """Structured metadata paired with native MCP audio content."""

    result_state: Literal["empty"] | None
    reserved_usd: float | None
    async_task: dict[str, Any] | None
    route_variant: str | None


class BalanceOut(TypedDict, total=False):
    team: str | None
    team_name: str | None           # the display name — a slug alone can't be recognised as wrong
    identity: str | None            # WHOSE grant this is; the answer to "wrong team? whose login?"
    balance_usd: float | None
    balance_micro: int | None
    holds_micro: int | None
    error: str | None
    detail: str | None
    teams: list[str] | None         # when a person is in several and none is active
    hint: str | None


class TeamTool(TypedDict, total=False):
    name: str | None
    base_url: str | None


class MyToolsOut(TypedDict, total=False):
    team: str | None
    team_label: str | None   # the team's label on shared provider accounts (Watch's `agent`), for tools with team_label fields
    team_name: str | None
    identity: str | None
    count: int | None
    tools: list[TeamTool] | None
    error: str | None
    detail: str | None
    teams: list[str] | None
    hint: str | None


# The caller's address for the tool call running in this task, resolved from the inbound MCP
# request by `_bearer`: the origin of its calls and the key of every per-IP limit it meets.
# Task-scoped, so concurrent tool calls never see each other's address.
_caller_ip: ContextVar[str] = ContextVar("treg_mcp_caller_ip", default="")
_caller_asn: ContextVar[str] = ContextVar("treg_mcp_caller_asn", default="")
# The MCP host behind that tool call (`clientInfo.name`, inbound User-Agent), forwarded the same way.
_caller_host: ContextVar[tuple[str, str]] = ContextVar("treg_mcp_caller_host", default=("", ""))
# The end user the session acts for, off the transport, so the model can neither pick nor switch it.
# Every tool reads it from here, never from its arguments: none can read another end user's data.
_caller_end_user: ContextVar[str | None] = ContextVar("treg_mcp_caller_end_user", default=None)


def _host_of(ctx: Context | ServerRequestContext[Any, Any], headers: Any) -> tuple[str, str]:
    """On the stateless transport only a 2026-07-28+ request carries `clientInfo` on every request;
    an older client reports it at `initialize` alone, so its tool calls have only the User-Agent."""
    user_agent = headers.get("user-agent") or headers.get("User-Agent") or ""
    return _client_name(ctx), printable_ascii(user_agent)


def _bearer(ctx: Context) -> str:
    """The caller's token, straight from the request headers. Every tool starts here, so it also
    records the caller's address (`_caller_ip`) for the internal calls that follow.

    Returns "" when absent — every authenticated tool then fails closed with an instruction rather
    than a stack trace, because a missing token is the single most likely first-run problem.
    """
    headers = ctx.headers or {}
    _caller_ip.set(client_ip.from_headers(headers, None) if headers else "")
    _caller_asn.set(client_ip.asn_of(headers))
    _caller_host.set(_host_of(ctx, headers))
    _caller_end_user.set(_inbound_end_user(ctx))
    raw = headers.get("authorization") or headers.get("Authorization") or ""
    return raw.removeprefix("Bearer ").removeprefix("bearer ").strip()


def _without_purchase_pointers(body: Any) -> Any:
    """Strip anything that points at a payment page out of a relayed 402.

    The real body nests everything under `detail` and repeats the top-up URL inside a prose
    `message` ("add funds: https://…/app#billing"), so this walks the structure, drops `topup_url`
    wherever it appears, and removes every line carrying any URL, whichever host we run as. The
    diagnosis survives; the invitation to pay does not.
    """
    def scrub(v: Any) -> Any:
        if isinstance(v, dict):
            return {k: scrub(x) for k, x in v.items() if k != "topup_url"}
        if isinstance(v, list):
            return [scrub(x) for x in v]
        if isinstance(v, str) and ("http://" in v or "https://" in v):
            return "\n".join(ln for ln in v.splitlines() if "http://" not in ln and "https://" not in ln).rstrip()
        return v

    return scrub(body)


def _balance_autotopup_on(body: Any) -> bool:
    detail = body.get("detail") if isinstance(body, dict) else None
    return isinstance(detail, dict) and detail.get("autotopup_enabled") is True


def _retry_can_pass(detail: dict) -> bool:
    """Whether waiting may help a call auto top-up is on for: a refill may come, or calls now
    running may give back enough."""
    return not detail.get("autotopup_held") or detail.get("retry_can_pass") is True


def _refusal_code(body: Any) -> str | None:
    if not isinstance(body, dict):
        return None
    detail = body.get("detail")
    code = detail.get("error") if isinstance(detail, dict) else None
    if code is None:
        code = body.get("error")
    return code if isinstance(code, str) else None


def _usd_exact(micro: int) -> str:
    return f"${micro / 1_000_000:.6f}".rstrip("0").rstrip(".")


def _balance_hint(detail: dict) -> str:
    """What to do after a refusal for the team's balance, from the refusal's own figures: a call
    larger than what is left does not stop the calls the balance still covers."""
    need = detail.get("estimated_cost_micro") or detail.get("price_micro")
    have = detail.get("balance_micro")
    left = type(need) is int and type(have) is int and 0 < have < need
    autotopup = detail.get("autotopup_enabled") is True
    held = detail.get("autotopup_held") if autotopup else None
    if not left and not held:
        return _BALANCE_AUTOTOPUP_HINT if autotopup else _BALANCE_HINT
    if held:
        why = ("no automatic refill will come: the balance is not below the team's refill threshold"
               if held == "above_threshold" else "the next automatic refill cannot start yet")
        by_hand = ("add funds by hand or raise that threshold" if held == "above_threshold"
                   else "add funds by hand")
        fix = (f"Auto top-up is on, but {why}. This call can pass once calls now running finish, or after a "
               "manual top-up: wait for `retry_after` before retrying it." if _retry_can_pass(detail) else
               f"Do not retry this call: auto top-up is on, but {why}.")
        fix += f" A team admin can {by_hand} under Team → Billing in the treg dashboard."
    elif autotopup:
        fix = ("Auto top-up is enabled, so wait for `retry_after` before retrying this call or ask a team "
               "admin to check Team → Billing in the treg dashboard.")
    else:
        fix = "Do not retry this call until a team admin adds funds under Team → Billing in the treg dashboard."
    if not left:
        return ("The team's prepaid balance is not enough for this call. "
                f"{fix} Free tools, available :free variants and tools marked own_key: true can still run.")
    return (f"This call needs about {_usd_exact(need)} and the team's prepaid balance is {_usd_exact(have)}. "
            f"{fix} Paid tools that need no more than the balance still run, and so do free tools, "
            "available :free variants and tools marked own_key: true.")


def _payment_refusal(status: int, headers: Mapping[str, str], body: Any) -> tuple[Any, str | None]:
    admitted_no = status == 403 and is_admission_refusal(headers, body)
    if status != 402 and not admitted_no:
        return body, None
    # The MCP surface cannot link to purchases of digital goods.
    body = _without_purchase_pointers(body)
    if is_balance_refusal(headers, body):
        return body, _balance_hint(body["detail"])
    if (status == 402 and headers.get("X-Treg-Error")
            and not headers.get("X-Treg-Idempotent-Replay") and _refusal_code(body) == "own_key_out_of_credit"):
        return body, ("Do not retry with this team key. The team's own provider account is out of credit. "
                      "Ask a team admin to top up that provider account or connect another key.")
    if admitted_no:
        return body, "treg won't pay for this call on this team; the body names the way around it"
    return body, None


def _query_values(ep: dict | None, name: str, value: Any) -> list[str]:
    """Structured value(s) for one query key, using the catalog's declared wire encoding."""
    return catalog_store.query_values(ep, name, value)


def _call_method(method: str | None, ep: dict | None, body: Any, is_hub: bool) -> tuple[str, bool]:
    method = (method or (ep or {}).get("method") or ("POST" if body is not None or is_hub else "GET")).upper()
    return method, method in _PARAMS_AS_QUERY


def _call_inputs(ep: dict | None, inline: str, reads_query: bool, params: dict | list | None,
                 query: dict | None, body: Any) -> tuple[list[tuple[str, str]], Any]:
    # httpx drops an inline query when params= is passed. Preserve it and repeated keys.
    pairs = parse_qsl(inline, keep_blank_values=True) if inline else []
    args = params if params is not None else {}
    for src in (args if reads_query and isinstance(args, dict) else {}, query or {}):
        for key, value in src.items():
            if value is not None:
                pairs.extend((key, encoded) for encoded in _query_values(ep, key, value))
    the_body = body if body is not None else (None if reads_query else args)
    # A query-only POST must not acquire an implicit JSON object on the way to the catalog.
    if params is None and body is None and ep and ep.get("strict_query"):
        the_body = None
    return pairs, the_body


async def _observed_stats(endpoint_ids: list[str]) -> dict[str, dict]:
    """What treg has measured across real calls to these endpoints — `{}` if it can't be read.

    HTTP and MCP use the exact same process cache assembled by bootstrap. A cold or
    unavailable reader is optional telemetry: ranking falls back to deterministic score order.
    """
    if not endpoint_ids:
        return {}
    reader = _endpoint_observation_reader
    if reader is None:
        logging.getLogger("treg.mcp").warning("endpoint observation reader is not configured")
        return {}
    try:
        return await reader.get_many(endpoint_ids)
    except Exception:
        logging.getLogger("treg.mcp").warning("endpoint stats unavailable", exc_info=True)
        return {}


def _oauth_claims(token: str) -> dict | None:
    """If this is an OAuth access token we issued FOR THIS SERVER, its claims; otherwise None.

    Returning None is not a rejection — it means "not an OAuth token", and the caller falls through
    to the per-org and identity tokens that Codex uses. What IS a rejection, silently and on purpose,
    is a token whose `aud` names a different resource: the user granted that to someone else's MCP
    server, and honouring it here would spend their treg balance on a consent they never gave us.
    """
    from .domain.identity import mcp_oauth

    return mcp_oauth.read_access_token_any(token)


def _mcp_caller_id(token: str) -> str | None:
    if not token:
        return None
    if (claims := _oauth_claims(token)) is not None:
        org_id, user_id = claims.get("org"), claims.get("sub")
        if (isinstance(org_id, int) and not isinstance(org_id, bool)
                and isinstance(user_id, int) and not isinstance(user_id, bool)):
            from .domain.identity import session

            key = session.derived_key("mcp-caller")
            return hmac.new(key, f"oauth:{int(org_id)}:{int(user_id)}".encode(), hashlib.sha256).hexdigest()[:16]
    return caller_key(token)


def _email_deadline_arm(token: str) -> str:
    return _caller_arm(token, get_settings().mcp_email_deadline_rate, "email-deadline")


def _caller_arm(token: str, rate: float, salt: str) -> str:
    if rate <= 0 or not token:
        return "off"
    caller_id = _mcp_caller_id(token)
    if not caller_id:
        return "off"
    digest = hashlib.sha256(f"{salt}:{caller_id}".encode()).digest()
    bucket = int.from_bytes(digest[:8], "big") / 2**64
    if bucket < rate:
        return "treatment"
    return "control" if bucket < min(1.0, 2 * rate) else "unenrolled"


def _auth_kind(token: str) -> tuple[str, str | None]:
    return discovery_events.auth_kind(token, oauth=bool(token) and _oauth_claims(token) is not None)


def _elapsed_ms(started: float) -> int:
    return max(0, int((time.monotonic() - started) * 1000))


def _capture_mcp_event(
    event: str, token: str, properties: dict[str, Any], *, source: str = "mcp",
    team_slug: str | None = None, host: tuple[str, str] | None = None,
) -> None:
    if not analytics.enabled():
        return
    try:
        auth_kind, identity_org_slug = _auth_kind(token)
        team_slug = team_slug or identity_org_slug
        host_name, host_ua = host if host is not None else _caller_host.get()
        arms = output_experiments.arms(token) if token and source == "mcp" else {}
        analytics.capture(caller_key(token) or "anonymous", event, {
            **_ANON_MCP_PROPS,
            "source": source,
            "mcp_client": printable_ascii(host_name, 64) or None,
            "mcp_user_agent": printable_ascii(host_ua, 100) or None,
            "mcp_caller": _mcp_caller_id(token),
            "auth_kind": auth_kind,
            **output_experiments.properties(arms),
            **properties,
            **({"team": team_slug} if team_slug else {}),
        })
    except Exception:  # noqa: BLE001 - telemetry must not interrupt the tool
        pass


@dataclass
class _ToolUsage:
    outcome: str = "error"
    team_slug: str | None = None
    count: int | None = None
    result_source: str | None = None
    category: FeedbackCategory | None = None
    failure_kind: str | None = None
    http_status: int | None = None

    def capture(self, tool: str, token: str, started: float,
                host: tuple[str, str] | None = None) -> None:
        try:
            props = {"tool": tool, "outcome": self.outcome, "duration_ms": _elapsed_ms(started)}
            if tool == "balance":
                weight = (analytics.sample_weight(get_settings().mcp_balance_event_sample_percent)
                          if self.outcome == "ok" else 1.0)
                if weight is None:
                    return
                props["sample_weight"] = weight
                if self.failure_kind is not None:
                    props["failure_kind"] = self.failure_kind
                    if self.http_status is not None:
                        props["http_status"] = self.http_status
            if tool in ("my_tools", "resources_list"):
                props["count"] = self.count
            if tool == "resources_list":
                props["result_source"] = self.result_source
            if tool == "feedback":
                props["category"] = self.category
            _capture_mcp_event(f"mcp_{tool}_called", token, props, source="mcp",
                               team_slug=self.team_slug, host=host)
        except Exception:  # noqa: BLE001 - telemetry must not interrupt the tool
            pass


@contextmanager
def _tool_usage(tool: str, token: str):
    if (entered := _call_tool_entered.get()) is not None:
        entered[0] = True
    started = time.monotonic()
    usage = _ToolUsage()
    try:
        yield usage
    finally:
        usage.capture(tool, token, started)


def _unknown_argument_names(names: list[str]) -> list[str]:
    cleaned = []
    for raw in names:
        name = printable_ascii(str(raw))
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_-]*", name):
            continue
        if re.match(r"(?:treg_|[spr]k[-_]|gh[pous]_|glpat-|AKIA|ASIA|AIza|xox[baprs]-)", name):
            continue
        cleaned.append(name[:64])
        if len(cleaned) == 10:
            break
    return cleaned


def _unknown_endpoint_shape(raw: str) -> dict[str, int | bool]:
    path = raw.partition("?")[0].partition("#")[0].strip()
    first, dot, _ = path.partition(".")
    provider = first.lower()
    providers = catalog_store.load().provider_meta
    known = provider == "treg" or provider in providers
    if not known:
        normalized = re.sub(r"[\W_]+", "", provider)
        known = bool(normalized) and any(
            re.sub(r"[\W_]+", "", name.lower()) == normalized for name in providers
        )
    return {
        "unknown_segments": min(10, path.count(".") + 1) if path else 0,
        "unknown_known_provider": known,
        "unknown_has_routed_prefix": provider == "treg" and bool(dot),
        "unknown_has_query": "?" in raw,
        "unknown_has_upper": any(c.isupper() for c in path),
        "unknown_has_slash": "/" in path,
    }


def _capture_call_refused(
    failure_kind: str, *, tool: Any, started: float,
    token: str = "", raw_endpoint_id: Any = None, did_you_mean_count: int | None = None,
    org_problem: dict | None = None, ctx: ServerRequestContext[Any, Any] | None = None,
    scope: dict | None = None, host: tuple[str, str] | None = None,
    team_slug: str | None = None, unknown_arguments: list[str] | None = None,
) -> None:
    if not analytics.enabled():
        return
    try:
        if not isinstance(tool, str) or (tool not in _TEAM_CALL_TOOLS and not _is_usage_tool(tool)):
            return
        if ctx is not None:
            headers = getattr(getattr(ctx, "request", None), "headers", None) or {}
            raw = headers.get("authorization") or headers.get("Authorization") or ""
            token = raw.removeprefix("Bearer ").removeprefix("bearer ").strip()
            arguments = (ctx.params or {}).get("arguments")
            raw_endpoint_id = arguments.get("endpoint_id") if isinstance(arguments, dict) else None
            host = _host_of(ctx, headers)
        elif scope is not None:
            token = _bearer_from_scope(scope)
            host = ("", Headers(raw=scope.get("headers", [])).get("user-agent", ""))
        if tool == "review":
            _capture_review(token, "review", arguments if ctx is not None else {},
                            _ToolUsage(outcome=failure_kind), host=host)
            return
        if tool not in _TEAM_CALL_TOOLS:
            outcome = "validation_error" if failure_kind == "invalid_arguments" else failure_kind
            _ToolUsage(outcome=outcome).capture(tool, token, started, host)
            return
        if unknown_arguments and token:
            unknown_arguments = [name for name in unknown_arguments if name != token[:64]]
        ep = variant = base = None
        shape = {}
        if isinstance(raw_endpoint_id, str):
            path = raw_endpoint_id.partition("?")[0]
            try:
                base, variant = call_variant.split(path)
            except call_variant.UnknownVariant:
                pass
            if failure_kind == "unknown_endpoint":
                shape = _unknown_endpoint_shape(raw_endpoint_id)
            elif base is not None:
                ep = catalog_store.load().by_id.get(base)
        _capture_mcp_event("mcp_call_refused", token, {
            "tool": tool,
            "variant": variant,
            "failure_kind": _org_failure_kind(org_problem) if org_problem is not None else failure_kind,
            "endpoint_id": ep["id"] if ep is not None else None,
            "provider": ep.get("provider") if ep is not None else None,
            "capability": ep.get("capability") if ep is not None else None,
            "did_you_mean_count": did_you_mean_count,
            "unknown_arguments": unknown_arguments or None,
            "duration_ms": _elapsed_ms(started),
            **shape,
        }, source="mcp", team_slug=team_slug, host=host)
    except Exception:  # noqa: BLE001 - telemetry must not interrupt the refusal
        pass


def _inbound_end_user(ctx: Context) -> str | None:
    """The end user the MCP connection names, blank included: the API refuses a blank one."""
    return next((str(v) for k, v in (ctx.headers or {}).items() if k.lower() == "x-treg-end-user"), None)


def _inbound_meta(ctx: Context) -> dict[str, str]:
    """The connection's `X-Treg-Meta`, as a header to send on, or none."""
    meta = next((str(v) for k, v in (ctx.headers or {}).items() if k.lower() == "x-treg-meta"), "")
    return {"X-Treg-Meta": meta} if meta else {}


def _not_for_end_users(ctx: Context) -> dict | None:
    """The refusal of a tool that shows the team's own account to a session of one end user."""
    if _inbound_end_user(ctx) is None:
        return None
    return {"error": "end_user_unsupported",
            "detail": "this session acts for one end user, and this tool shows the team's own account"}


def _need_token() -> dict:
    base = get_settings().public_url.rstrip("/")
    return {
        "error": "not authenticated",
        "detail": (
            f"This MCP server needs a treg token. Get one at {base} "
            "(sign in, then Settings -> copy token) and set it as the TREG_TOKEN environment "
            "variable for this server."
        ),
    }


@dataclass(frozen=True)
class _Grant:
    """An MCP bearer in the terms treg's own code reads: the credential `require_member` takes, and
    the team it is pinned to ("" when none)."""
    credential: str
    team: str = ""


async def _grant(token: str) -> _Grant:
    """Turn whatever the caller presented into a credential treg's own code understands.

    Two kinds of credential arrive here and only one of them is native. A per-org or identity token
    (what Codex sends) passes straight through. An OAuth access token does NOT: it is ours, issued by
    our authorization server, and the rest of treg has never heard of it.

    So it is exchanged rather than forwarded — validated here, then presented onward as a short-lived
    identity token for the user it names, pinned to the ORG THE HUMAN CHOSE at consent. That keeps
    OAuth inside this module instead of teaching `require_member` a third token type, and it means
    the team on the grant is the team that gets billed, with no per-call guessing.

    Found by running the flow rather than by testing the pieces: `_oauth_claims` validated a token
    perfectly while every tool still forwarded the raw bearer and got "not signed in".
    """
    claims = _oauth_claims(token)
    if claims is None:
        # Not an OAuth access token — a per-org or identity token, forwarded as-is. But an identity
        # token may PIN a team in its own claim (the dashboard's org-scoped "API key", so it works as
        # a bare MCP bearer where no team can be named). If it does, the grant names that team so
        # `_resolve_org` takes its "pinned" path instead of asking "which team?".
        from .domain.identity import session as _session
        return _Grant(token, (_session.read_identity_claims(token) or {}).get("org") or "")

    from .domain.identity import session

    known = await callers.granted_team(claims)
    if known is None:
        return _Grant(token)
    return _Grant(session.make_identity(known.user_id, token_version=known.token_version, ttl=120,
                                        sso_org_id=claims.get("sso_org_id")), known.team)


async def _member(grant: _Grant, slug: str | None = None) -> Caller:
    """The member `grant` acts as, in team `slug` (default: the team it is pinned to). Raises the
    `HTTPException` the HTTP routes answer with."""
    async with session_maker() as db:
        return await require_member(None, grant.credential, slug or grant.team, "", db)


async def _signed_in(grant: _Grant) -> auth_use_cases.CurrentIdentity | None:
    """Who `grant` signs in as, as `GET /auth/me` answers it: None where that route answers 401,
    and that route's `HTTPException` for any other refusal."""
    try:
        return await auth_use_cases.current_identity(grant.credential, "")
    except auth_use_cases.TeamSSORequired as exc:
        raise HTTPException(403, str(exc)) from exc
    except auth_use_cases.IdentityLookupError:
        return None
    except HTTPException as exc:
        if exc.status_code == 401:
            return None
        raise


async def _teams(grant: _Grant) -> list[dict]:
    """The teams `grant` sees, as `GET /orgs` lists them. Raises that route's `HTTPException`."""
    async with session_maker() as db:
        identity = await identify(grant.credential, grant.team, "", db, scope_allows=lambda _org_id: True)
        return await teams.visible_orgs(identity.user.id, grant.credential, grant.team, "", db)


def _refusal(exc: HTTPException) -> dict:
    """Keep the member refusal and explain how to repair this MCP connection."""
    if exc.detail in ("revoked key", "invalid token"):
        return {"detail": exc.detail, "hint": _dead_mcp_key_problem()["hint"]}
    refusal = token_refusal(exc.detail) or {"detail": str(exc.detail)}
    if exc.detail == "disabled key":
        refusal["hint"] = "To switch teams in MCP, replace the saved key or reconnect with OAuth. " + refusal["hint"]
    return refusal


def _db_tool(tool, *, status_key="status"):
    """Answer a refused DB connection, or unreadable old calls, before the SDK turns the exception into tool error text.
    A CallToolResult preserves the error fields outside the tool's success schema."""
    @wraps(tool)
    async def run(*args, **kwargs):
        try:
            return await tool(*args, **kwargs)
        except Exception as exc:
            if isinstance(exc, old_calls.OldCallsUnavailable):
                out = {"detail": old_calls.UNAVAILABLE, "error": "old_calls_unavailable", status_key: 503,
                       "whose_error": "treg", "retry_after": str(old_calls.RETRY_AFTER_S)}
            elif answers_db_busy(exc):
                analytics.capture_fault(exc, component="db_pool")
                out = {**SATURATED, "error": "treg_saturated", status_key: 503, "whose_error": "treg",
                       "retry_after": SATURATED_HEADERS["Retry-After"]}
            else:
                analytics.capture_fault(exc, component="mcp_tool")
                raise
            return CallToolResult(content=[TextContent(type="text", text=json.dumps(out))],
                                  structured_content=out, is_error=True)
    return run


# A write's `status` is a string receipt, e.g. "received".
_db_write = partial(_db_tool, status_key="status_code")


def _invalid(exc: ValidationError) -> dict:
    """The body an HTTP route answers a request body `exc` refused with."""
    return {"detail": jsonable_encoder([{**error, "loc": ("body", *error["loc"])}
                                        for error in exc.errors(include_url=False)])}


_INVITATION_TOOLS = ("review", "mark", "feedback")
# A custom invitation asks for no tool, so every scope shows it.
_CUSTOM_HINT = "custom"


def _accepted_hints(token: str) -> str:
    """Invitation kinds this credential's scopes permit the agent to answer."""
    claims = _oauth_claims(token)
    if claims is None:
        return ",".join((*_INVITATION_TOOLS, _CUSTOM_HINT))
    from .domain.identity import mcp_oauth
    granted = mcp_oauth.mcp_permissions(claims.get("scope", ""))
    return ",".join((*(kind for kind in _INVITATION_TOOLS if _V1_TOOL_SCOPES[kind] in granted),
                     _CUSTOM_HINT))


def _client_info(token: str, *, client_name: str, invites: bool = False) -> ClientInfo:
    """What MCP says about the calling software: the surface, the host the transport names, the
    bearer-derived caller and the invitations the host shows. Attribution, never authorization."""
    host_name, host_user_agent = _caller_host.get()
    # Omission selects legacy hints, so an empty value opts out.
    accepted = (
        _accepted_hints(token)
        if invites and not _is_openai_client({"user-agent": host_user_agent}, host_name)
        else ""
    )
    return ClientInfo(name=_norm_client(client_name), hints=accepted,
                      mcp_client=printable_ascii(host_name) or None, mcp_user_agent=host_user_agent or None,
                      mcp_caller=_mcp_caller_id(token) or None)


async def _call_grant(token: str, method: str, endpoint_id: str, *, ctx: Context,
                      refused, variant: str | None = None) -> _Grant | dict:
    """The credential and team for this call, or the refusal to return before sending it."""
    try:
        grant = await _grant(token)
        _, slug, problem = await _resolve_org(grant)
    except Exception as exc:
        if not answers_db_busy(exc):
            raise
        url = _call_url("/call", call_variant.spell(endpoint_id, variant))
        reply = await mcp_calls.intake_saturated(
            mcp_calls.REQUESTS.build_request(method, url), exc,
            client=_client_info(token, client_name="mcp"))
        out = {**_call_receipt(endpoint_id, reply), "body": _body(reply.response)}
        _measure_answer(ctx, None, reply, out, _Delivery("error", keep=True))
        return out
    if problem:
        refused("org_lookup_failed", org_problem=problem)
        return problem
    return replace(grant, team=slug or grant.team)


async def _run_call(token: str, grant: _Grant, request: httpx.Request, *,
                    client_name: str, invites: bool = False, variant: str | None = None,
                    audio_limit: int = 0, routed_async_wait_budget_s: float | None = None) -> mcp_calls.Reply:
    """A call tool's `request` on the call road, as the member `grant` proves, with
    MCP's attribution and from the address of the MCP request: never as the request's own headers
    say."""
    return await mcp_calls.call(
        request, credential=grant.credential, org=grant.team,
        client=_client_info(token, client_name=client_name, invites=invites), end_user=_caller_end_user.get(),
        origin=Origin(ip=_caller_ip.get(), asn=_caller_asn.get()), app=_app(),
        variant=variant, audio_limit=audio_limit, routed_async_wait_budget_s=routed_async_wait_budget_s)


_UNSAFE_SEGMENTS = frozenset({".", ".."})


def _leaves_route(endpoint_id: str) -> bool:
    """Whether a `.` or `..` segment, at any depth of percent-encoding, could move the call off its
    route: httpx collapses those before the in-process request, and the caller's credential rides it.

    Empty segments (a mid-path `//`, or `%2F` that only becomes empty after decoding) stay under the
    route and must pass: own-tool paths carry percent-encoded URLs in a single segment (e.g. a GSC
    `feedpath` of `https%3A%2F%2F…`), and refusing the empty that appears only after `unquote` blocked
    them. An empty `endpoint_id` is still refused.
    """
    path = endpoint_id.partition("?")[0].partition("#")[0]
    if path == "":
        return True
    for _ in range(4):
        segments = path.split("/")
        # A trailing slash is a real upstream path (`tool/items/`), not a way out.
        if segments[-1] == "" and len(segments) > 1:
            segments = segments[:-1]
        if any(s in _UNSAFE_SEGMENTS for s in segments):
            return True
        decoded = unquote(path)
        if decoded == path:
            return False
        path = decoded
    return True


_UNSAFE_ID_ERROR = {"error": "endpoint_id may not contain a '.' or '..' path segment",
                    "hint": "pass a catalog id or '<tool-name>/<path>' exactly"}


def _route_headers(endpoint_id: str, headers: dict | None,
                   variant: str | None) -> tuple[dict | None, str | None, str | None]:
    """A variant that stays on the paid path (`daily_free.as_route`) rides as `X-Treg-Route`, as `/call/`
    does it: (headers, the variant left for the sponsored road, a conflict message or None)."""
    if not daily_free.as_route(endpoint_id, variant):
        return headers, variant, None
    sent = [str(v) for k, v in (headers or {}).items() if k.lower() == call_variant.ROUTE_HEADER]
    if conflict := next((c for v in sent if (c := call_variant.route_conflict(v, variant))), None):
        return headers, None, conflict
    kept = {k: v for k, v in (headers or {}).items() if k.lower() != call_variant.ROUTE_HEADER}
    return {**kept, "X-Treg-Route": variant}, None, None


def _call_url(route: str, endpoint_id: str) -> str:
    url = f"{route}/{endpoint_id}"
    path = httpx.URL(_INTERNAL_BASE + url).path
    if _leaves_route(endpoint_id) or not path.startswith(route + "/"):
        raise httpx.InvalidURL(f"{endpoint_id!r} does not stay under {route}/")
    return url


_ID_SEGMENT = re.compile(r"[A-Za-z0-9][A-Za-z0-9._~:@+-]*")


def _plain_id(value: str) -> bool:
    """Whether `value` is one plain path segment, as a catalog id, a hub tool id or a call id is:
    the HTTP routes take no other, so neither do the tools."""
    return isinstance(value, str) and bool(_ID_SEGMENT.fullmatch(value)) and not _leaves_route(value)


def _response_mime(r: httpx.Response) -> str:
    return r.headers.get("content-type", "").partition(";")[0].strip().lower()


class _Binary(dict):
    """Distinguish our receipt from a provider's JSON object with the same keys."""


def _body(r: httpx.Response, *, binary_size: int | None = None) -> Any:
    mime = _response_mime(r)
    if binary_size is not None:
        return _Binary(binary=True, content_type=mime[:255] or "application/octet-stream", bytes=binary_size)
    try:
        body = r.json()
    except (ValueError, RecursionError):
        if not r.content:
            return ""
        if not mcp_calls.binary_mime(mime):
            try:
                text = r.content.decode("utf-8")
                return text if r.encoding == "utf-8" else r.text
            except UnicodeDecodeError:
                pass
        return _Binary(binary=True, content_type=mime[:255] or "application/octet-stream", bytes=len(r.content))
    # A lone surrogate parsed out of an upstream's JSON makes the SDK's pydantic dump raise, and the
    # agent gets "Error serializing to JSON" with no body, call_id or cost for a call it paid for.
    # pydantic cannot write the escape, so the surrogate becomes U+FFFD (treg/jsontext.py).
    return jsontext.scrub_surrogates(body) if jsontext.may_hold_surrogates(r.content) else body


_DEAD_KEY_ERROR = "not signed in, or this token is invalid or expired"
_DISABLED_KEY_ERROR = "not signed in because this MCP key is disabled"
_PINNED_TEAM_ERROR_PREFIX = "the team named in this grant ("
_NO_TEAMS_ERROR = "this account is not a member of any team"
_AMBIGUOUS_TEAM_ERROR = "this account belongs to several teams and none is marked active"


def _org_failure_kind(problem: dict) -> str:
    error = problem.get("error")
    if error in (_DEAD_KEY_ERROR, _DISABLED_KEY_ERROR):
        return "dead_key"
    if isinstance(error, str) and error.startswith(_PINNED_TEAM_ERROR_PREFIX):
        return "team_unavailable"
    if error == _NO_TEAMS_ERROR:
        return "no_teams"
    if error == _AMBIGUOUS_TEAM_ERROR:
        return "ambiguous_team"
    return "org_lookup_failed"


def _member_failure_kind(status: int) -> str:
    return {
        400: "member_bad_request",
        401: "member_unauthorized",
        403: "member_forbidden",
    }.get(status, "member_lookup_failed")


def _key_problem(exc: HTTPException) -> dict:
    refusal = _refusal(exc)
    if "hint" not in refusal:
        return _dead_mcp_key_problem()
    error = _DISABLED_KEY_ERROR if exc.detail == "disabled key" else _DEAD_KEY_ERROR
    return {"error": error, **refusal}


def _compact_team_tool(*, description: str, annotations: ToolAnnotations):
    """Register compact JSON text while preserving the Python tool's signature and dict return."""
    def register[F: Callable[..., Awaitable[Any]]](fn: F) -> F:
        output = get_type_hints(fn)["return"]
        adapter = TypeAdapter(output)
        defaults = dict.fromkeys(get_type_hints(output))

        @wraps(fn)
        async def invoke(*args, **kwargs) -> CallToolResult:
            out = await fn(*args, **kwargs)
            if isinstance(out, CallToolResult):
                return out
            try:
                text = to_json(out, fallback=str).decode()
            except PydanticSerializationError:
                text = jsontext.dumps(out, separators=(",", ":"), default=str)
                out = jsontext.scrub_surrogates(out)
            # For an explicit CallToolResult the SDK validates but skips its usual null padding.
            structured = adapter.validate_python(defaults | out)
            return CallToolResult(content=[TextContent(type="text", text=text)], structured_content=structured)

        mcp.add_tool(invoke, description=description, annotations=annotations, structured_output=True)
        return fn
    return register


def _read_tool_with_org_hint(*, description: str):
    """Keep the repair hint in structuredContent when the read tool's schema omits it."""
    def register(tool):
        @wraps(tool)
        async def invoke(*args, **kwargs):
            out = await tool(*args, **kwargs)
            if isinstance(out, dict) and out.get("error") and out.get("hint"):
                return CallToolResult(content=[TextContent(type="text", text=jsontext.dumps(out, indent=2))],
                                      structured_content=out)
            return out

        mcp.add_tool(invoke, description=description, annotations=_READS, structured_output=True)
        return tool
    return register


def _dead_mcp_key_problem() -> dict:
    """The saved MCP bearer is dead - CLI login does not refresh it. Name the cause and the repair.

    A static Authorization header written by `treg mcp install --with-token` (the Python CLI's and older
    binaries' plain `treg mcp install`) survives `treg login` and session-
    secret rotation. Agents that only see "not signed in" then re-login the CLI and get nowhere.
    Point them at `treg mcp install --oauth`, which rewrites every managed client to URL-only so the
    client can authorize itself (Claude Code `/mcp`, Codex `codex mcp login`, Cursor/opencode OAuth).
    A key the user set by hand (dsh's `TREG_TOKEN`, a hand-written entry) is out of the installer's
    reach, so the hint also says to replace it. This hint is the one place the repair is documented.
    """
    return {
        "error": _DEAD_KEY_ERROR,
        "hint": (
            "Do not retry treg MCP tools in this session. CLI login cannot refresh this live "
            "connection. Ask the user to re-authenticate and restart the MCP client. "
            "This MCP server holds its own saved key, separate from the CLI login, and that key is "
            "no longer valid. Run `treg update`, then `treg mcp install --oauth` (needs no login), "
            "restart the agent, then authorize treg in the client (Claude Code: `/mcp`, then "
            "Authenticate; Codex: `codex mcp login treg`; Cursor/opencode: follow the client's "
            "sign-in prompt). If you set this key yourself (for example the `TREG_TOKEN` "
            f"environment variable), replace it with a current team key from "
            f"{get_settings().public_url.rstrip('/')} and restart the agent."
        ),
    }


async def _known_team(grant: _Grant) -> tuple[int, str] | None:
    """`(org_id, slug)` of the team the call road answers `grant` as, when it does; None sends
    `_resolve_org` the long way, where each refusal gets its own explanation."""
    if not grant.credential or (not grant.team and _needs_org_header(grant.credential)):
        return None
    try:
        caller = await callers.member(grant.credential, grant.team)
    except HTTPException:
        return None
    return caller.org_id, caller.org.slug


async def _resolve_org(grant: _Grant) -> tuple[int | None, str | None, dict | None]:
    """Return (org_id, current slug, problem). Only unpinned identities may use the active team."""
    if (known := await _known_team(grant)) is not None:
        return *known, None
    pinned = grant.team
    if pinned:
        try:
            orgs = await _teams(grant)
        except HTTPException as exc:
            if exc.status_code == 401:
                return None, None, _key_problem(exc)
            orgs = []
        exact = [o for o in orgs if o.get("slug") == pinned]
        if len(exact) == 1:
            return int(exact[0]["org_id"]), exact[0]["slug"], None
        prev = [o for o in orgs if o.get("previous_slug") == pinned]
        if len(prev) == 1:
            return int(prev[0]["org_id"]), prev[0]["slug"], None
        return None, None, {"error": f"{_PINNED_TEAM_ERROR_PREFIX}{pinned}) is no longer available"}

    try:
        me, refused = await _signed_in(grant), False
    except HTTPException:
        me, refused = None, True
    if me is not None and me.org_id:
        return int(me.org_id), me.org, None

    try:
        orgs = await _teams(grant)
    except HTTPException as exc:
        if exc.status_code == 401:
            return None, None, _key_problem(exc)
        orgs = None
    if me is None and not refused:
        return None, None, _dead_mcp_key_problem()
    if orgs is None:
        return None, None, {"error": "could not read the teams for this token"}
    if not orgs:
        return None, None, {"error": _NO_TEAMS_ERROR}
    active = [o for o in orgs if o.get("active")]
    chosen = active[0] if active else (orgs[0] if len(orgs) == 1 else None)
    if chosen is None:
        return None, None, {
            "error": _AMBIGUOUS_TEAM_ERROR,
            "teams": [o.get("slug") for o in orgs],
            "hint": "ask the human which team to use, then set TREG_TOKEN to that team's token "
                    "(treg org agent-new) so the choice is unambiguous",
        }
    return int(chosen["org_id"]), chosen.get("slug"), None


async def _whose_grant(grant: _Grant, slug: str | None, *, oauth: bool) -> dict:
    """`{team, team_name, identity, hint}` — enough for a human to spot the WRONG team.

    A slug on its own can look plausible to an agent and to the person reading over its shoulder,
    and neither of them can tell it apart from
    the team they meant; the first signal that anything was wrong was money missing from a balance
    nobody had opened. The display name and the account the grant belongs to are what make the
    mismatch legible — most of the time it is the OTHER half that differs, an OAuth consent given by
    one login while the CLI is signed in as another, which is exactly why `treg org ls` did not list
    the team the connector was spending from.

    Best-effort by construction: this is a label on an answer that is already correct, so a failure
    to read the display name must never cost the caller their balance.
    """
    out: dict[str, Any] = {"team": slug}
    try:
        me = await _signed_in(grant)
        if me is not None and me.email:
            out["identity"] = me.email
        try:
            orgs = await _teams(grant)
        except HTTPException:
            orgs = None
        for o in orgs if isinstance(orgs, list) else []:
            if o.get("slug") == slug:
                out["team_name"] = o.get("name")
                break
        else:
            # The grant names a team this identity's own list does not — worth saying out loud
            # rather than leaving as a silent blank.
            if slug and isinstance(orgs, list):
                out["hint"] = (f"this connection spends from {slug!r}, which is not among this "
                               f"account's teams — check who authorised it")
    except Exception:
        logging.getLogger("treg.mcp").warning("could not label the grant's team", exc_info=True)
    if oauth:
        # Only an OAuth grant HAS a team to move. A header token carries its own team already, and
        # `treg mcp grants` would list nothing for it.
        out.setdefault("hint", "to spend from a different team, the human who authorised this "
                               "connection runs `treg mcp grants` then `treg mcp use-team "
                               "<grant> <team>` — no need to reconnect")
    return out


# The catalog - read straight from memory. Still credentialed: the transport challenges first.

# Bounded fail-open budget for team BYOK/connected-account access annotation on catalog_search.
ACCESS_LOOKUP_TIMEOUT_S = 2.0
_SEARCH_LIMIT_MAX = 25


def _needs_org_header(token: str) -> bool:
    """Only an unpinned identity token needs its team named before `require_member`; per-org
    tokens resolve their org natively and OAuth/org-pinned tokens name it in `_grant`."""
    from .domain.identity import session as _session

    claims = _session.read_identity_claims(token)
    return claims is not None and not claims.get("org")


async def _ask_as_team(token: str, meta: dict[str, str], what: str,
                       ask: Callable[[CatalogReader], Awaitable[dict]]) -> tuple[str | None, str | None, dict | None]:
    """`ask` as the connection's team, read with its `meta` header, within `ACCESS_LOOKUP_TIMEOUT_S`:
    how it went (None when the token speaks for no team that may read the catalog), the team, and
    the answer when it came."""
    if not token:
        return None, None, None
    from .domain.identity import mcp_oauth

    is_oauth = mcp_oauth.looks_like_access_token(token)
    if is_oauth:
        claims = mcp_oauth.read_access_token_any(token)
        if claims is None or "treg:read" not in mcp_oauth.mcp_permissions(claims.get("scope", "")):
            return None, None, None
    slug = None
    try:
        async with asyncio.timeout(ACCESS_LOOKUP_TIMEOUT_S):
            grant = await _grant(token)
            slug = grant.team or None
            if not slug and is_oauth:
                return None, None, None
            if not slug and _needs_org_header(token):
                _, slug, _ = await _resolve_org(grant)
                if not slug:
                    return None, None, None
            answer = await ask(CatalogReader(
                token=grant.credential, org=slug or "", end_user=_caller_end_user.get() is not None,
                tagged=any(value.strip() for value in meta.values())))
    except HTTPException:
        return "http_error", slug, None
    except Exception as exc:
        if answers_db_busy(exc):
            analytics.capture_fault(exc, component="db_pool")
            return "error", slug, None
        logging.getLogger("treg.mcp").warning("%s unavailable", what, exc_info=True)
        return ("timeout" if isinstance(exc, TimeoutError) else "error"), slug, None
    return "ok", slug, answer


def _app():
    from .api import app  # deferred: bootstrap imports THIS module while assembling api:app
    return app


async def _mark_connected_rows(out: TeamSearchOut, token: str, meta: dict[str, str], *,
                               offers: bool = True) -> tuple[str | None, str | None, daily_free.Offers]:
    """Rows the team's own account or key serves, from `/catalog/endpoints/access`'s answer read
    with the connection's `meta` header; returns how the lookup went, the team, and the lookup's
    daily free offers (none when it did not run, or when `offers` is false: the caller holds them
    already)."""
    from .routers.call import endpoints_access
    from .routers.sponsored import callers_of

    rows = [row for row in out.get("results") or () if row.get("kind") != "hub"]
    if not rows:
        return None, None, daily_free.Offers()

    teams: list[str] = []

    async def ask(reader: CatalogReader) -> dict:
        async with session_maker() as db:
            caller = await require_member(None, reader.credential, reader.org, "", db)
            if caller.org is not None:
                teams.append(caller.org.slug)
            return await endpoints_access([row["endpoint_id"] for row in rows], caller, reader, db,
                                          callers_of(_app()), offers=offers)
    status, slug, answer = await _ask_as_team(token, meta, "catalog search access", ask)
    slug = slug or next(iter(teams), None)
    if status != "ok":
        return status, slug, daily_free.Offers()
    results = answer["results"]
    offered = daily_free.Offers(answer.get("daily_free") or {}, answer.get("daily_free_unsupported"))

    marked = False
    for row in rows:
        access = results.get(row["endpoint_id"])
        if not isinstance(access, dict):
            continue
        tier = access.get("tier")
        if tier in ("tool", "credential"):
            if access.get("metered") is False and not access.get("fallback"):
                row["usd_per_call"] = 0.0
                row.pop("usd_range", None)
                row.pop("price_varies", None)
        elif tier != "routed" or access.get("own_key") is not True:
            continue
        row["own_key"] = True
        row["no_key_needed"] = True
        marked = True
    if marked:
        note = "Rows marked own_key can use your team's connected account or key automatically."
        existing = (out.get("hint") or "").rstrip(". ")
        out["hint"] = f"{existing}. {note}" if existing else note
    return "ok", slug, offered


def _not_offered(out: TeamSearchOut, why: str) -> TeamSearchOut:
    """A `free=true` page for a caller that can never make a sponsored call: no rows, and why."""
    return {**{k: v for k, v in out.items() if k != "next"}, "count": 0, "total_matches": 0, "results": [],
            "hint": (f"no daily free for this connection: {why.removesuffix('.')}."
                     " Omit free (or set free=false) to search the full catalog.")}


async def _team_free_page(token: str, meta: dict[str, str], query: str, limit: int, added_within_days: int | None,
                          sort: str | None) -> tuple[search_app.Page | None, daily_free.Offers]:
    """The team's `free=true` page as `/catalog/search?free=1` answers it for the connection's
    caller, which leaves what the team's capability pins refuse out of the ranking, the count and
    the cut, with the offers on it; or no page, and why the caller is offered no daily free. No page
    and no offers when the token speaks for no team or the ask fails: the page is then built here,
    without the pins."""
    from .routers.catalog import search_answer
    from .routers.sponsored import callers_of

    async def ask(reader: CatalogReader) -> dict:
        async with session_maker() as db:
            answer, _ = await search_answer(
                reader, _caller_ip.get() or "?", query, limit, added_within_days, sort or "", "", True,
                _app().state.endpoint_observation_reader, db, callers_of(_app()))
        return answer
    status, _, answer = await _ask_as_team(token, meta, "catalog free search", ask)
    if status != "ok":
        return None, daily_free.Offers()
    if why := answer.get("daily_free_unsupported"):
        return None, daily_free.Offers(unsupported=why)
    cat = catalog_store.load()
    rows = [(cat.by_id[row["id"]], float(row.get("score") or 0.0)) for row in answer["results"]]
    stats = {row["id"]: row["observed"] for row in answer["results"] if row.get("observed")}
    offered = {row["id"]: row["daily_free"] for row in answer["results"] if row.get("daily_free")}
    return search_app.Page(rows, int(answer["total"]), False, stats, {}, False), daily_free.Offers(offered)


def _mark_daily_free(out: TeamSearchOut, offered: daily_free.Offers, looked_up: bool, *, free: bool,
                     shown: price_arms.Prices = price_arms.CONTROL,
                     arms: output_experiments.Arms = output_experiments.CONTROL) -> int:
    """`daily_free` on each row the team may try at no cost (`daily_free.pools_of`), a routed one
    included, with its numbers where the access lookup brought them. Own keys keep priority in
    templates. When the lookup answered (`looked_up`), its offers decide, so a row the team's source
    or capability pins rule out is not marked; otherwise every row any caller may try is. Returns how
    many rows it gave the sponsored call as their template."""
    cat = catalog_store.load()
    marked, available, paused, sponsored_templates = False, False, False, 0
    for row in out.get("results") or ():
        ep = None if row.get("kind") == "hub" else cat.by_id.get(row["endpoint_id"])
        if ep is None:
            continue
        if looked_up:
            offer = offered.rows.get(row["endpoint_id"])
        else:
            pools = daily_free.pools_of(ep)
            offer = daily_free.terms(pools, endpoint_id=ep["id"]) if pools else None
        if offer is None:
            continue
        row["daily_free"] = catalog_views.daily_free(offer, shown.row_price(ep["id"], _list_price(cat, ep)))
        marked = True
        if not daily_free.available_now(offer):
            paused |= bool(offer.get("unavailable_until"))
            if free:
                row.pop("call_template", None)
            continue
        available = True
        if row.get("call_template") and row.get("own_key") is not True:
            row["call_template"] = _mcp_call_template(
                ep, variant=call_variant.SPONSORED, response_fields=_template_response_fields(cat, ep, arms))
            sponsored_templates += 1
    handoff = arms.get("mcp_free_handoff") == "handoff"
    if paused:
        out["daily_free_note"] = (
            "Use :free where available. Paused rows resume at the UTC time shown. " + _DAILY_FREE_APPROVAL
            if handoff else catalog_views.DAILY_FREE_PAUSED_NOTE)
        if available:
            out["daily_free_note"] += " An own_key template keeps the plain id for your team's key."
    elif marked and handoff:
        note = _DAILY_FREE_TEMPLATE if available else 'Daily free calls are used up. Try "<id>:free" after reset.'
        out["daily_free_note"] = f"{note} {_DAILY_FREE_APPROVAL}"
    elif marked:
        out["daily_free_note"] = _DAILY_FREE_NOTE if available else _DAILY_FREE_USED_UP_NOTE
    if free and marked and not available:
        out.pop("next", None)
    return sponsored_templates


def _mark_routes(out: TeamSearchOut) -> None:
    """`routes` on each routed row whose rules make its variants differ, in the short lines the CLI
    search page prints (`route_rules.search_notes`). Not on a free page: a `:free` call runs the base rules."""
    cat = catalog_store.load()
    notes: dict[str, dict] = {}
    shown: list[dict] = []
    for row in out.get("results") or ():
        ep = None if row.get("kind") == "hub" else cat.by_id.get(row["endpoint_id"])
        if ep is None or ep.get("kind") != "routed" or not (cap := ep.get("capability")):
            continue
        if cap not in notes:
            notes[cap] = route_rules_app.search_notes(cap)
        if routes := catalog_views.search_routes([{"id": ep["id"], "kind": "routed", **notes[cap]}]):
            row["routes"] = {r["id"]: r["runs"] for r in routes}
            shown += routes
    if shown:
        out["routes_note"] = catalog_views.routes_note(shown)


async def _routed_costs(arms: output_experiments.Arms, endpoint_ids: list[str]) -> dict:
    """The routed costs a price arm shows, from the cache only, or `{}`."""
    reader = _endpoint_observation_reader
    if not endpoint_ids or reader is None or not price_arms.wants_routed_costs(arms):
        return {}
    try:
        return await reader.routed_costs(endpoint_ids)
    except Exception:
        logging.getLogger("treg.mcp").warning("routed costs unavailable", exc_info=True)
        return {}


async def _search_prices(out: TeamSearchOut, arms: output_experiments.Arms) -> price_arms.Prices:
    """The caller's price arms over this page (`routers.views.prices`)."""
    cat = catalog_store.load()
    eps = [ep for row in out.get("results") or ()
           if row.get("kind") != "hub" and (ep := cat.by_id.get(row.get("endpoint_id"))) is not None]
    costs = await _routed_costs(arms, [ep["id"] for ep in eps if ep.get("kind") == "routed"])
    return price_arms.prices(arms, [(ep["id"], _list_price(cat, ep)) for ep in eps], costs, search=True)


def _list_price(cat: catalog_store.Catalog, ep: dict) -> str:
    return catalog_views.cost_usd(cat.cost_view(ep.get("cost"), ep.get("provider")))


def _show_search_prices(out: TeamSearchOut, shown: price_arms.Prices) -> None:
    """In a price arm, each row's `price` as the CLI prints it, beside its unchanged numbers."""
    if not shown.active:
        return
    cat = catalog_store.load()
    rows = out.get("results") or []
    for i, row in enumerate(rows):
        ep = None if row.get("kind") == "hub" else cat.by_id.get(row.get("endpoint_id"))
        if ep is not None:
            rows[i] = price_arms.with_price(row, shown.row_price(ep["id"], _list_price(cat, ep)), after="usd_per_call")


def _asker(token: str, host: tuple[str, str], team_slug: str | None,
           arms: output_experiments.Arms) -> discovery_events.Asker:
    kind, identity_org_slug = _auth_kind(token)
    host_name, host_ua = host
    return discovery_events.Asker(
        source="mcp", auth_kind=kind, team=team_slug or identity_org_slug, arms=arms,
        mcp_caller=_mcp_caller_id(token), mcp_client=printable_ascii(host_name, 64) or None,
        mcp_user_agent=printable_ascii(host_ua, 100) or None)


def _capture_catalog_search(
    out: SearchOut | None, *, query: str, started: float,
    host: tuple[str, str], token: str, meta: dict, access_status: str | None, access_slug: str | None,
    free: bool, offered: daily_free.Offers, arms: output_experiments.Arms, sponsored_templates: int = 0,
) -> None:
    if not analytics.enabled():
        return
    try:
        error = out.get("error") if out is not None else None
        results = (out.get("results") or []) if out is not None and not error else []
        if error == "invalid_option":
            outcome = "invalid_option"
        elif out is None or error:
            outcome = "error"
        else:
            outcome = "ok" if results else "empty"
        cat = meta.get("cat") or catalog_store.load()
        props = discovery_events.search_properties(
            outcome=outcome, search_id=meta.get("search_id"), started=started, query=query, body=out,
            rows=discovery_events.shown_rows(results, cat, id_key="endpoint_id", offers=offered.rows),
            total_matches=out.get("total_matches") if out else None,
            verdict=out.get("verdict") if out else None, sort=out.get("sort") if out else None,
            added_within_days=out.get("added_within_days") if out else None, free_only=free,
            access_status=access_status,
            connected_shown=sum(1 for row in results if row.get("own_key") is True),
            daily_free_template_shown=sponsored_templates if results else 0,
            daily_free_unsupported=bool(offered.unsupported), judge_ms=meta.get("judge_ms"),
            judge_error=meta.get("judge_error"), baseline_empty=meta.get("baseline_empty"),
            found=meta.get("found"), suggested=meta.get("suggested"))
        if "routed_price_v2" in arms and results:
            props.update(meta["search_prices"].search_properties())
        asker = _asker(token, host, access_slug or meta.get("team_slug"), arms)
        discovery_events.capture(discovery_events.SEARCH_EVENT, token, asker, props)
    except Exception:  # noqa: BLE001
        pass


def _with_skill(result: SearchOut, skill: public_skills.Skill) -> SearchOut:
    from .routers.catalog import skill_card

    read = f'catalog_get(endpoint_id="{skill.name}")'
    first = f"If the skill could help with your task, read its steps: {read}."
    return {"query": result.get("query"), "skill": skill_card(skill) | {"read": f"{read}: {catalog_views.SKILL_HELP}"},
            **result, "next": " ".join(filter(None, (first, result.get("next"))))}


@_db_tool
async def _run_catalog_search(
    query: str, ctx: Context, limit: int, *,
    added_within_days: int | None, sort: str | None, free: bool = False, task: str | None = None,
) -> TeamSearchOut:
    started = time.monotonic()
    token = _bearer(ctx)
    host = _caller_host.get()
    arms = output_experiments.arms(token)
    meta: dict = {}
    out = None
    access_status = access_slug = None
    limit = max(1, min(limit, _SEARCH_LIMIT_MAX))
    end_user = _inbound_end_user(ctx)
    unsupported = daily_free.unsupported(CatalogReader.of_headers(ctx.headers or {}))
    free_page, offered = None, daily_free.Offers(unsupported=unsupported)
    sponsored_templates = 0
    if free and end_user is None and not unsupported:
        free_page, offered = await _team_free_page(token, _inbound_meta(ctx), query, limit,
                                                   added_within_days, sort)
    try:
        async with skill_suggestion.suggesting(
                query, task, plain=not (free or sort or added_within_days), by_task=arms.get("skill_pick") == "task",
                identify=lambda: _search_identity(ctx), client_ip=_caller_ip.get() or None) as suggesting:
            result = await _catalog_search_impl(query, limit, ctx=ctx, meta=meta,
                                                added_within_days=added_within_days, sort=sort, free=free,
                                                free_page=free_page, arms=arms, task=task)
            suggestion = await suggesting
        listed = not result.get("error") and bool(result.get("results"))
        shown = await _search_prices(result, arms) if listed else price_arms.CONTROL
        if free and not result.get("error") and offered.unsupported:
            result = _not_offered(result, offered.unsupported)
        elif not result.get("error") and result.get("results"):
            _attach_search_templates(result, end_user=end_user is not None, arms=arms)
            if not free:
                _mark_routes(result)
            if end_user is None:
                access_status, access_slug, looked = await _mark_connected_rows(
                    result, token, _inbound_meta(ctx), offers=free_page is None)
                if not offered.unsupported and free_page is None:
                    offered = looked
            if offered.unsupported:
                if free:
                    result = _not_offered(result, offered.unsupported)
            else:
                sponsored_templates = _mark_daily_free(
                    result, offered, free_page is not None or access_status == "ok", free=free, shown=shown, arms=arms)
        if result.get("results") and not result.get("error"):
            _show_search_prices(result, shown)
            meta["search_prices"] = shown
        if not result.get("error"):
            meta["suggested"] = suggestion.properties()
            if suggestion.skill is not None and arms.get("public_skill") != "hidden":
                result = _with_skill(result, suggestion.skill)
        out = result
        return out
    finally:
        _capture_catalog_search(out, query=query, started=started, host=host, token=token,
                                meta=meta, access_status=access_status, access_slug=access_slug,
                                free=free, offered=offered, arms=arms, sponsored_templates=sponsored_templates)


_PATH_PLACEHOLDER = re.compile(r"\{([^{}]+)\}")


def _caller_path_params(ep: dict) -> set[str]:
    provider = oauth_providers.get(ep.get("provider") or "")
    credential_params = getattr(provider, "credential_path_params", frozenset())
    return set(_PATH_PLACEHOLDER.findall(ep.get("path") or "")) - credential_params


def _required_header_names(ep: dict[str, Any]) -> set[str]:
    names: set[str] = set()
    headers = (ep.get("input") or {}).get("headers")
    if isinstance(headers, dict):
        for name, spec in headers.items():
            if isinstance(spec, dict) and spec.get("required"):
                names.add(str(name).lower())
    platform_rules = ep.get("platform_request")
    if isinstance(platform_rules, dict):
        for path, expected in platform_rules.items():
            if str(path).startswith("headers.") and expected is not None:
                names.add(str(path).split(".", 1)[1].lower())
    return names


def _has_active_siblings(cat: catalog_store.Catalog, ep: dict[str, Any]) -> bool:
    cap = ep.get("capability")
    if not cap:
        return False
    return any(
        other["id"] != ep["id"] and not other.get("status") and not catalog_store.paused(other)
        for other in cat.for_capability(cap)
    )


def _search_template_eligible(cat: catalog_store.Catalog, ep: dict[str, Any]) -> bool:
    kind = ep.get("kind")
    inp = ep.get("input") or {}
    return (
        kind != "hub"
        and not ep.get("status")
        and not catalog_store.paused(ep)
        and (
            kind == "routed"
            or (catalog_store.routed_parent(cat, ep.get("capability")) is None
                and not _has_active_siblings(cat, ep))
        )
        and not (ep.get("team_label") or ep.get("caller_email"))
        and not _uses_call_media(ep)
        and inp.get("bodyType") != "multipart"
        and not _required_header_names(ep)
    )


def _endpoint_declares_inputs(ep: dict[str, Any]) -> bool:
    return any(
        (ep.get(section) or {}).get(slot)
        for section in ("input", "test_request")
        for slot in ("pathParams", "queryParams", "body", "headers", "files")
    )


def _template_satisfies_checks(cat: catalog_store.Catalog, ep: dict[str, Any], args: dict[str, Any]) -> bool:
    from .application.call import resolve as call_resolve

    reads_query = ep["method"] in _PARAMS_AS_QUERY
    query = args.get("params" if reads_query else "query") or {}
    pairs = tuple(
        (name, encoded) for name, value in query.items() if value is not None
        for encoded in catalog_store.query_values(ep, name, value)
    )
    body = args.get("body", None if reads_query else args.get("params"))
    body_type = (ep.get("input") or {}).get("bodyType")
    if body is None:
        # Mirrors _call_impl, which sends {} on write methods when params and body are both omitted.
        sent = b"" if (reads_query or body_type == "form") else b"{}"
    elif body_type == "form":
        sent = urlencode({key: str(value).lower() if isinstance(value, bool) else value
                          for key, value in body.items()}, doseq=True).encode()
    else:
        sent = (body if isinstance(body, str) else json.dumps(body)).encode()
    query_values = call_resolve.QueryValues(pairs)
    try:
        call_resolve._enforce_catalog_query(ep, query_values, bool(sent))
        if cat.platform_eligible(ep) and ep.get("kind") != "routed":
            call_resolve._enforce_platform_request(ep, sent, headers={}, query=query_values)
    except call_resolve.ResolutionFailed:
        return False
    return True


def _template_response_fields(cat: catalog_store.Catalog, ep: dict[str, Any],
                              arms: output_experiments.Arms) -> list[str] | None:
    if arms.get("mcp_routed_list_template") != "output_only" or ep.get("kind") != "routed":
        return None
    contract = cat.contracts.get(ep.get("capability"))
    if contract and any(contract.output[key].get("type") == "array" for key in contract.required_output):
        return ["output"]
    return None


def _search_call_template(cat: catalog_store.Catalog, ep: dict[str, Any], *, end_user: bool = False,
                          arms: output_experiments.Arms = output_experiments.CONTROL) -> str | None:
    if not _search_template_eligible(cat, ep):
        return None
    if end_user:
        from .domain.connections import end_users as end_user_rules

        provider = oauth_providers.get(ep.get("provider") or "")
        if end_user_rules.reads_team_account(ep, getattr(provider, "auth_kind", "")):
            return None
    try:
        template = _mcp_call_template(ep, response_fields=_template_response_fields(cat, ep, arms))
        if not template:
            return None
        args = json.loads(template)
    except (AttributeError, KeyError, TypeError, ValueError):
        return None
    if not isinstance(args, dict):
        return None
    if set(args) <= {"endpoint_id", "authorization_method", "response_fields"} and _endpoint_declares_inputs(ep):
        return None
    reads_query = ep["method"] in _PARAMS_AS_QUERY
    query_args = args.get("params" if reads_query else "query") or {}
    if not _caller_path_params(ep).issubset(query_args):
        return None
    if not _template_satisfies_checks(cat, ep, args):
        return None
    return template


def _attach_search_templates(out: TeamSearchOut, *, end_user: bool = False,
                             arms: output_experiments.Arms = output_experiments.CONTROL) -> None:
    cat = catalog_store.load()
    attached = False
    for row in out.get("results") or ():
        ep = cat.by_id.get(row["endpoint_id"])
        if row.get("kind") == "hub" or ep is None:
            continue
        if template := _search_call_template(cat, ep, end_user=end_user, arms=arms):
            row["call_template"] = template
            attached = True
    if attached:
        out["next"] = _SEARCH_CALL_GUIDANCE


@_compact_team_tool(
    description=(
        f"Search {_ENDPOINTS} API endpoints by WHAT YOU WANT TO DO. Use plain task words: "
        "'work email', 'backlinks for a domain', 'tiktok comments', 'keyword search volume'; a "
        "provider or platform name lists what it offers. Returns each endpoint's id, provider, "
        "price quote, and whether treg can serve it without you owning an API key. When present, "
        "usd_range shows the price span and price_varies signals variable pricing; price, a "
        "sentence, is the cost to plan with, and usd_per_call stays the list quote. Read `verdict`: "
        "strong = these do it; closest = nearest, check catalog_get; none = not in the catalog: tell "
        "the user and offer to file catalog_request. Use it when a task needs data or an API you have no key for. "
        f"Covers {_CATALOG_DOMAINS_SUMMARY}. "
        "Recently added tools: added_within_days=N (1-365; 30 is a good default) keeps tools added "
        "in the last N days, sort='newest' lists newest first; with either, query may be empty. "
        "free=true keeps only tools marked daily free (a few calls a day at no cost); query may be empty."
        f" {_SEARCH_CALL_GUIDANCE}"
    ),
    annotations=_READS,
)
async def catalog_search(query: str, ctx: Context, limit: int = 8, added_within_days: int | None = None,
                         sort: str | None = None, free: bool = False,
                         task: Annotated[str | None, Field(description=_TASK_PARAM)] = None) -> TeamSearchOut:
    return await _run_catalog_search(query, ctx, limit,
                                     added_within_days=added_within_days, sort=sort, free=free, task=task)


async def _search_identity(ctx: Context | None, meta: dict | None = None) -> tuple[int | None, str | None]:
    """`(org_id, email)` for a judged search's cap and record: best effort, never a gate.

    They are what a later `call` (audit.CallRecord) carries, so they are what the outcome joins on;
    resolving them costs the same in-process round trips `balance` makes, and only while v2 runs.
    """
    token = _bearer(ctx) if ctx is not None else ""
    if not token:
        return None, None
    try:
        grant = await _grant(token)
        org_id, slug, _problem = await _resolve_org(grant)
        if meta is not None and slug:
            meta["team_slug"] = slug
        me = await _signed_in(grant)
        return org_id, me.email if me is not None else None
    except Exception:
        logging.getLogger("treg.mcp").warning("search: identity unresolved", exc_info=True)
        return None, None


def _search_usd_range(ep: dict, cost: dict) -> list[float] | None:
    routed = ep.get("kind") == "routed"
    bounds = ep.get("cost_range_usd") if routed else [cost.get("usd_min"), cost.get("usd")]
    if not isinstance(bounds, list) or len(bounds) != 2:
        return None
    if not all(type(value) in (int, float) and math.isfinite(value) for value in bounds):
        return None
    lo, hi = (round(float(value), 9) for value in bounds)
    return [lo, hi] if lo < hi else None


def _search_price_fields(ep: dict, cost: dict) -> TeamSearchResult:
    fields: TeamSearchResult = {}
    if usd_range := _search_usd_range(ep, cost):
        fields["usd_range"] = usd_range
    price = ep.get("price") or {}
    table = price.get("table") or cost.get("table") or ()
    settle = ep.get("settle") if isinstance(ep.get("settle"), dict) else {}
    metered = cost.get("type") not in (None, "free") and (
        cost.get("type") == "per_result"
        or cost.get("unit") in ("character", "utf8_byte")
        or any(cost.get(key) for key in ("usage", "reserve", "reported_charge"))
        or bool(price.get("rates"))
        or bool(ep.get("reserve"))
        or bool(settle.keys() & {"count", "reported", "usage", "plugin", "tiers"})
        or any(row.get("times") for row in table)
    )
    if (usd_range or cost.get("varies") or ep.get("miss_billed_by")
            or cost.get("display_suffix") == "+" or cost.get("display_prefix") == "up to " or metered):
        fields["price_varies"] = True
    return fields


def _routed_line(ep: dict, on_page: set[str]) -> str:
    """A routed row's line: how many children treg picks among, and how many of them the page left
    out (the job's other vendors are `more_providers`)."""
    children = ep.get("routed_children") or []
    unseen = sum(child not in on_page for child in children)
    if len(children) == 1:
        return f"served by {children[0]}, the job's one provider today"
    return f"treg picks among {len(children)} providers" + (
        f" — {unseen} of them not shown here; catalog_get('{ep['id']}') ranks them all" if unseen else " below")


async def _catalog_search_impl(
    query: str, limit: int = 8, *, ctx: Context | None = None,
    added_within_days: int | None = None, sort: str | None = None, free: bool = False,
    meta: dict | None = None, free_page: search_app.Page | None = None,
    arms: output_experiments.Arms = output_experiments.CONTROL, task: str | None = None,
) -> SearchOut:
    """The use case is `application.catalog_search`: the shipped ranker's page, the job-first
    answer over it where it runs, and the records. This layer resolves who is asking (the hub's
    lists and the search's record both need it) and shapes the rows for an agent, in the caller's
    output `arms`. With a recently-added option the page is `search_app.added_page` instead: a
    date list, no judge.
    `free_page`, when given, is the `free=true` page already built for the caller's team."""
    from .application.call.resolve import anonymous_served
    cat = catalog_store.load()
    if meta is not None:
        meta["cat"] = cat
    limit = max(1, min(limit, _SEARCH_LIMIT_MAX))
    try:
        opts = catalog_store.added_options(added_within_days, sort)
    except catalog_store.AddedOptionError as e:
        return {"error": "invalid_option", "detail": str(e)}
    # While a list limits the hub, only a caller in it (by team or by email) sees hub rows.
    token = _bearer(ctx) if ctx is not None else ""
    hub_slug = hub_email = None
    if get_settings().hub_enabled and get_settings().hub_limited and token:
        hub_slug, hub_email = await _hub_reader(token)
        if meta is not None and hub_slug:
            meta["team_slug"] = hub_slug
    from .routers.catalog import _provider_display
    if free_page is not None:
        page = free_page
    elif opts.active:
        page = await search_app.added_page(
            query, cat, limit, opts, caller=search_app.Caller(hub_slug=hub_slug, hub_email=hub_email),
            observed=_observed_stats, only=daily_free.is_sponsored if free else None)
    elif free:
        page = await search_app.free_page(query, cat, limit, observed=_observed_stats)
    else:
        page = await search_app.search(
            query, limit, cat=cat, source="mcp",
            caller=search_app.Caller(hub_slug=hub_slug, hub_email=hub_email),
            observed=_observed_stats, identify=lambda: _search_identity(ctx, meta), provider_display=_provider_display,
            client_ip=(_caller_ip.get() or None) if ctx is not None else None, task=task)
    ranked, stats, hidden, total, _steering = page.rows, page.stats, page.hidden, page.total, page.steering
    led = catalog_store.led_by(query, cat)   # a named provider leads: its rows' scores carry the lead
    if meta is not None:
        meta.update(search_id=page.search_id,
                    judge_ms=page.log.get("judge_ms"), judge_error=page.log.get("judge_error"),
                    baseline_empty=page.lexical_empty if page.log else None,
                    found=page.found)
    results = []
    on_page = {ep["id"] for ep, _ in ranked}
    for ep, score in ranked:
        obs = stats.get(ep["id"]) or {}
        cost = (ep.get("cost") if ep.get("kind") == "hub" else cat.cost_view(ep.get("cost"), ep.get("provider"))) or {}
        results.append({
            "endpoint_id": ep["id"],
            **({"kind": "hub"} if ep.get("kind") == "hub" else {}),
            "name": ep.get("name") or (ep.get("summary") or "")[:70],
            "provider": ep.get("provider"),
            **({"routed": _routed_line(ep, on_page)} if _steering and ep.get("kind") == "routed" else {}),
            # a judged answer: the job this row does, and (on a job's first row) how many of its
            # vendors the page left out; no probability is shown
            **({"job": ep["capability"]} if page.judged and ep.get("capability") else {}),
            **({"more_providers": hidden[ep["id"]]} if page.judged and ep["id"] in hidden else {}),
            "usd_per_call": cat.advertised_usd(cost),
            **(_search_price_fields(ep, cost) if ep.get("kind") != "hub" else {}),
            # BOTH halves of tier 4's own truth, not just the price side: `platform_eligible` says
            # the row is priceable, `platform_key_for` says this deploy actually holds an enabled
            # key; an eligible-but-keyless row would refuse at call time.
            # a routed row is servable when any child is: its children carry the keys
            # a verified public row needs only the provider allow-list, no key (`anonymous_served`)
            "no_key_needed": ep.get("kind") == "hub" or cat.platform_eligible(ep) and (
                ep.get("kind") == "routed"
                and any(get_settings().platform_key_for(kid.get("provider")) or anonymous_served(kid) is not None
                        for i in ep.get("routed_children") or [] if (kid := cat.by_id.get(i)))
                or bool(get_settings().platform_key_for(ep.get("provider")))
                or anonymous_served(ep) is not None),
            "added": ep.get("added") or None,
            "score": None if page.judged or led else score,
            # The measured half of the answer, at the step where the agent is choosing.
            "works": obs.get("ok_rate"),
            "samples": call_band(obs.get("samples") or 0),
        })
    out = {"query": query, "count": len(results), "total_matches": total, "results": results}
    next_call = "follow its hints" if any(_uses_call_media(ep) for ep, _ in ranked) else "call(...)"
    next_step = f"catalog_get(endpoint_id) for parameters and pricing, then {next_call}. {_CALL_PRICE_NOTICE}"
    if free:
        out["daily_free_only"] = True
    if free and not opts.active:
        if results:
            one = total == 1
            out["hint"] = (f"{total} tool{'' if one else 's'} marked daily free"
                           + (f" match{'es' if one else ''} {query!r}" if query.strip() else ""))
            out["next"] = next_step
        elif query.strip():
            out["hint"] = (f"no tool marked daily free matches {query!r}. "
                           'Call catalog_search(query="", free=true) to list all daily-free tools, '
                           "or omit free to search paid and team-key tools.")
        else:
            out["hint"] = "this registry offers no tool marked daily free"
        return out
    if opts.active:
        out["sort"] = "newest" if opts.newest or not query.strip() else "best"
        if opts.days is not None:
            out["added_within_days"] = opts.days
        if opts.capped:
            out["capped_at_days"] = catalog_store.ADDED_DAYS_MAX
        within = f" in the last {opts.days} days" if opts.days else ""
        out["hint"] = ((f"added_within_days is capped at {catalog_store.ADDED_DAYS_MAX}. " if opts.capped else "")
                       + (f"{total} tools added{within}" + (f" match {query!r}" if query.strip() else "")
                          if results else f"no tool{' matching ' + repr(query) if query.strip() else ''} "
                                          f"was added{within or ' yet'}"))
        if results:
            out["next"] = next_step
        return out
    if page.verdict is not None:
        out["verdict"] = page.verdict
        if page.verdict == find_app.NONE:
            out["reason"] = page.reason
        out["jobs"] = [asdict(j) for j in page.jobs]
    if page.tie_truncated and not page.judged:
        # No silent caps: past this many equally-scoring rows the evidence sort never saw the rest,
        # so the tail is ordered by nothing in particular and must not read as a ranked answer.
        out["ranking_note"] = (f"{query!r} matches too broadly to rank on measured reliability past "
                               f"the first {catalog_store.RERANK_BAND} equally-scoring rows — "
                               f"add a word to narrow it")
    if page.verdict == find_app.NONE:
        # a catalog gap, read by the judge: the answer that stops an agent re-querying is to say
        # so and name the way to file it - no near misses, whose advice is the opposite. Where the
        # judge read which platform the task needs, the gap is that platform's: it is in the
        # catalog, this job on it is not.
        label = (cat.platforms.get(page.platform) or {}).get("label", page.platform) if page.platform else None
        has = f"the catalog has {label} but no tool for" if label else "the catalog has no tool for"
        out["hint"] = (f"{has} {query!r}; tell the user, and if they agree file it with catalog_request(capability=...): "
                       "requests steer which provider gets added next")
    elif not results:
        # the zero-result answer carries the rows that JUST missed the gate and which words they
        # missed — the caller is an LLM, and told exactly what to drop it re-queries correctly
        near = catalog_store.near_misses(query, cat)
        if near:
            out["near"] = near
            first = near[0]
            out["hint"] = (
                f"nothing matches {query!r} closely enough. Nearest: {first['endpoint_id']} "
                f"matches {', '.join(first['matches'])} but not {', '.join(first['missing'])} — "
                "drop the unmatched words, or say the task differently. If the catalog genuinely "
                "lacks it, offer the user to file it with catalog_request(capability=...)"
            )
        else:
            out["hint"] = (
                f"nothing matches {query!r} closely enough — try different task words. "
                "If the catalog genuinely lacks it, offer the user to file it with catalog_request(capability=...): "
                "requests steer which provider gets added next"
            )
    else:
        hint = _verdict_hint(page, cat)
        if hint:
            out["hint"] = hint
        out["next"] = next_step
    return out


def _verdict_hint(page, cat: catalog_store.Catalog) -> str | None:
    """What to do next with a v2 answer, in one line; the facts (each job's vendor count, what the
    page left out) are on `jobs` and the rows. A fitting job: where the rest of its vendors are
    (`catalog_get` on its routed row where it has one, else on its first row, which lists the
    others doing the job). Nearest matches: check before relying on one. A name: search by the
    job. A keyword page: ranked by words alone."""
    if page.verdict is None:
        return None
    if page.verdict == find_app.STRONG and page.jobs:
        first = page.jobs[0]
        parent = catalog_store.routed_parent(cat, first.capability)
        at = parent["id"] if parent is not None else next(
            ep["id"] for ep, _ in page.rows if ep.get("capability") == first.capability)
        rest = ", ".join(j.capability for j in page.jobs[1:4])
        return (f"{first.capability} does this; catalog_get('{at}') ranks every provider of it"
                + (f". Also on this page: {rest}" if rest else ""))
    if page.verdict == find_app.CLOSEST:
        return "no exact fit; read catalog_get before relying on one of these, or say the task differently"
    if page.verdict == find_app.NAME:
        return "this names a provider or platform; search by the job to compare providers"
    if page.verdict == find_app.KEYWORD:
        return "ranked by keywords only" + (" (the judge did not answer)" if page.reason and page.reason != find_app.NOT_TASK else "")
    return None


@mcp.tool(
    description=(
        "The catalog doesn't have what you need? Once the user agrees, file a tool request: "
        "one sentence saying what capability or provider is missing. Requests are the demand signal that decides which "
        "provider gets added next. Use AFTER catalog_search comes up empty, not instead of it. "
        "The reply lists existing tools the request's text matches (`matches`), which may already "
        "do the job; the request is recorded either way."
    ),
    # A harmless write (nothing upstream, nothing spent), but the text goes to the treg team: open world.
    annotations=ToolAnnotations(read_only_hint=False, destructive_hint=False, open_world_hint=True,
                                idempotent_hint=False),
    structured_output=True
)
async def catalog_request(capability: str, ctx: Context, note: str = "") -> TeamRequestOut:
    return await _catalog_request_impl(capability, ctx, note)


@mcp.tool(
    description=FEEDBACK_DESCRIPTION,
    annotations=ToolAnnotations(read_only_hint=False, destructive_hint=False, open_world_hint=True,
                                idempotent_hint=False),
    structured_output=True,
)
async def feedback(
    category: FeedbackCategory, message: str, ctx: Context,
    call_ids: list[str] | None = None, endpoint_id: str | None = None,
) -> FeedbackOut:
    return await _feedback_impl(category, message, ctx, call_ids, endpoint_id)


@mcp.tool(
    description=REVIEW_ROWS_DESCRIPTION + " When the user says not to be asked again, send only call_id "
                "and stop_asking=true: nothing is rated, and the offers stop.",
    annotations=ToolAnnotations(read_only_hint=False, destructive_hint=False, open_world_hint=True,
                                idempotent_hint=False),
    structured_output=True,
)
async def review(
    call_id: str, ctx: Context, usefulness: ReviewUsefulness | None = None, reason: str | None = None,
    rows: list[MarkItemIn] | None = None, stop_asking: bool = False,
) -> ReviewOut:
    if stop_asking:
        return await _record_feedback(_bearer(ctx), feedback_app.StopAskingIn, {}, feedback_app.stop_asking)
    return await _review_impl(call_id, usefulness, ctx, reason, rows=rows)


@mcp.tool(
    description=MARK_DESCRIPTION,
    annotations=ToolAnnotations(read_only_hint=False, destructive_hint=False, open_world_hint=True,
                                idempotent_hint=True),
    structured_output=True,
)
async def mark(
    call_id: str, basis: MarkBasis, items: list[MarkItemIn], ctx: Context,
    checked: int | None = None, evidence_call_id: str | None = None, note: str | None = None,
    replaces: int | None = None,
) -> MarkOut:
    if is_sponsored_call_id(call_id):
        return {"detail": feedback_app.SPONSORED_NOT_REVIEWABLE}
    body = {"call_id": call_id, "basis": basis,
            "items": [item.model_dump(exclude_none=True) for item in items]}
    optional = {"checked": checked, "evidence_call_id": evidence_call_id, "note": note,
                "replaces": replaces}
    body.update({key: value for key, value in optional.items() if value is not None})
    return await _record_feedback(_bearer(ctx), feedback_app.MarkIn, body, feedback_app.mark_from, client="mcp")


def _capture_review(token: str, channel: str, body: Any, usage: _ToolUsage, *,
                    host: tuple[str, str] | None = None) -> None:
    try:
        body = body if isinstance(body, dict) else {}
        ref, usefulness = body.get("call_id"), body.get("usefulness")
        if isinstance(ref, str):
            ref = ref.strip()
        if usage.outcome not in ("inserted", "already_reviewed"):
            ref = ref if isinstance(ref, str) and re.fullmatch(r"(?:sf1_)?[0-9a-f]{32}", ref) else None
        outcome = usage.outcome if usage.outcome in ("inserted", "error") else "refused"
        props = {
            "review_channel": channel, "outcome": outcome, "sample_weight": 1.0,
            "call_ref": ref,
            "usefulness": usefulness if usefulness in REVIEW_USEFULNESS else None,
            "has_reason": bool(body.get("reason")),
        }
        if isinstance(body.get("rows"), list):
            props["rows"] = len(body["rows"])
        if outcome != "inserted":
            props["error_kind"] = usage.failure_kind or ("unexpected" if outcome == "error" else usage.outcome)
        _capture_mcp_event("mcp_review_submitted", token, props, team_slug=usage.team_slug, host=host)
    except Exception:  # noqa: BLE001
        pass


@contextmanager
def _review_submission(token: str, channel: str, body: dict):
    usage = _ToolUsage()
    try:
        yield usage
    except TimeoutError:
        usage.failure_kind = "timeout_unknown"
        raise
    finally:
        _capture_review(token, channel, body, usage)


async def _review_impl(
    call_id: str, usefulness: ReviewUsefulness | None, ctx: Context, reason: str | None,
    *, rows: list["MarkItemIn"] | None = None,
) -> ReviewOut:
    if (entered := _call_tool_entered.get()) is not None:
        entered[0] = True
    token = _bearer(ctx) if ctx else ""
    body = {"call_id": call_id, "usefulness": usefulness, "reason": reason}
    with _review_submission(token, "review", body) as usage:
        if is_sponsored_call_id(call_id):
            usage.outcome = "sponsored"
            return {"detail": feedback_app.SPONSORED_NOT_REVIEWABLE}
        if rows:
            body["rows"] = [row.model_dump(exclude_none=True) for row in rows]
        return await _record_feedback(token, feedback_app.ReviewIn, body, feedback_app.review_from,
                                      client="mcp", usage=usage)


async def _feedback_impl(
    category: FeedbackCategory, message: str, ctx: Context,
    call_ids: list[str] | None, endpoint_id: str | None,
) -> FeedbackOut:
    token = _bearer(ctx)
    body = {"category": category, "message": message, "call_ids": call_ids or [], "endpoint_id": endpoint_id}
    with _tool_usage("feedback", token) as usage:
        return await _record_feedback(token, feedback_app.FeedbackIn, body, feedback_app.feedback_from, usage=usage)


@_db_write
async def _record_feedback(token: str, shape: type[BaseModel], body: dict, record, *,
                           client: str | None = None, usage: _ToolUsage | None = None) -> dict:
    """`body` read as `shape` and recorded by `record` as the member `token` proves, answered as its
    HTTP route answers it."""
    try:
        valid = shape.model_validate(body)
    except ValidationError as exc:
        if usage is not None:
            usage.outcome = "validation_error"
        return _invalid(exc)
    try:
        caller = await _member(await _grant(token))
    except HTTPException as exc:
        if usage is not None:
            usage.outcome = "org_error" if token else "missing_token"
        return _refusal(exc)
    if usage is not None:
        usage.team_slug = caller.org.slug
        if isinstance(valid, feedback_app.FeedbackIn):
            usage.category = valid.category
    attribution = {} if client is None else {"client": client, "end_user": _caller_end_user.get()}
    try:
        out = await record(caller, valid, **attribution)
    except feedback_app.Refused as exc:
        if usage is not None and isinstance(valid, feedback_app.ReviewIn):
            usage.outcome = f"http_{exc.status_code}"
        return {"detail": exc.detail}
    if usage is not None:
        if isinstance(valid, feedback_app.ReviewIn):
            if isinstance(out, tuple) and len(out) == 2 and isinstance(out[1], bool):
                usage.outcome = "inserted" if out[1] else "already_reviewed"
        else:
            usage.outcome = "ok"
    return out[0] if isinstance(out, tuple) else out


HUB_CREATE_DESCRIPTION = (
    "Publish a hub tool: a tool made of other tools, in your team's name. Send the four files as "
    "fields: `manifest` (recipe.json: name, summary, inputs, uses, pricing, and either steps or "
    "\"script\": \"run.js\"), `script` (run.js, script recipes only), `check` (check.json: sample "
    "inputs + the output fields the check must find), `readme` (markdown). treg validates them, runs "
    "check.json ONCE for real on your balance, and the version goes live on pass. On a 422 the answer "
    "names the exact field and rule to fix. Before you write the manifest: every tool in `uses` must "
    "exist - a catalog id (catalog_search) or one of your team's own tools; a credential the team does "
    "not hold yet is NEVER hard-coded into a script - register it first (treg secret add / tool add), "
    "then name the tool. `pricing`: a steps recipe declares {\"price_usd\": N}, a fixed price per "
    "successful run; a script declares {\"max_price_usd\": N} and sets its price in run.js with "
    "ctx.charge(usd, note) (a fee, per result, a margin on ctx.call's cost_usd), never above N. "
    "Callers run the result with call(tool_id, params)."
)
HUB_UPDATE_DESCRIPTION = (
    "Publish a NEW VERSION of a hub tool your team owns: the same four files as hub_create. The "
    "newest live version serves by default; `<tool_id>@N` pins an older one for 30 days."
)
HUB_MINE_DESCRIPTION = "Your team's hub tools: every version with its status, price, uses, and the check verdict."


@mcp.tool(
    description=HUB_CREATE_DESCRIPTION,
    annotations=ToolAnnotations(read_only_hint=False, destructive_hint=False, open_world_hint=True,
                                idempotent_hint=False),
    structured_output=True,
)
async def hub_create(
    manifest: dict[str, Any], check: dict[str, Any], readme: str, ctx: Context,
    script: str | None = None,
) -> HubPublishOut:
    return await _hub_publish_impl(ctx, {"manifest": manifest, "script": script, "check": check, "readme": readme})


@mcp.tool(
    description=HUB_UPDATE_DESCRIPTION,
    annotations=ToolAnnotations(read_only_hint=False, destructive_hint=False, open_world_hint=True,
                                idempotent_hint=False),
    structured_output=True,
)
async def hub_update(
    tool_id: str, manifest: dict[str, Any], check: dict[str, Any], readme: str, ctx: Context,
    script: str | None = None,
) -> HubPublishOut:
    if not _plain_id(tool_id):
        return {"error": "invalid_tool_id", "detail": f"{tool_id!r} is not a hub tool id"}
    return await _hub_publish_impl(ctx, {"manifest": manifest, "script": script, "check": check, "readme": readme},
                                   tool_id)


@_db_write
async def _hub_publish_impl(ctx: Context, body: dict, tool_id: str | None = None) -> HubPublishOut:
    """`body` published as the member the bearer proves, as `POST /hub/tools` publishes it, or as
    `PUT /hub/tools/{tool_id}` with `tool_id`: its check runs as that member in the bearer's team."""
    from .routers import hub as hub_routes

    grant = await _grant(_bearer(ctx))
    try:
        caller = await _member(grant)
        valid = hub_routes.PublishIn.model_validate(body)
        hub_routes.refuse_end_user(_caller_end_user.get() is not None)
        async with session_maker() as db:
            payload = await hub_routes.publish(
                valid, caller, db, origin=Origin(ip=_caller_ip.get(), asn=_caller_asn.get()), app=_app(),
                tool_id=tool_id)
    except ValidationError as exc:
        return {"error": "http_422", "detail": _invalid(exc)["detail"]}
    except HTTPException as exc:
        status, detail = exc.status_code, exc.detail
    else:
        return {"tool_id": payload.get("tool_id"), "version": payload.get("version"),
                "status": payload.get("status"), "call": payload.get("call"), "check": payload.get("check")}
    out: HubPublishOut = {"error": f"http_{status}", "detail": detail}
    if isinstance(detail, dict) and detail.get("error") == "manifest_invalid":
        out.update({"error": "manifest_invalid", "field": detail.get("field"), "rule": detail.get("rule")})
    return out


@mcp.tool(
    description=HUB_MINE_DESCRIPTION,
    annotations=ToolAnnotations(read_only_hint=True, destructive_hint=False, open_world_hint=False,
                                idempotent_hint=True),
    structured_output=True,
)
@_db_tool
async def hub_mine(ctx: Context) -> HubMineOut:
    from .application import hub as hub_app

    if refused := _not_for_end_users(ctx):
        return refused
    try:
        caller = await _member(await _grant(_bearer(ctx)))
    except HTTPException as exc:
        return {"error": f"http_{exc.status_code}", "detail": exc.detail}
    if not hub_app.enabled_for(caller.org.slug, caller.email):
        return {"error": "http_404", "detail": "Not Found"}
    async with session_maker() as db:
        return {"tools": await hub_app.mine(db, caller)}



@_db_write
async def _catalog_request_impl(
    capability: str, ctx: Context, note: str = ""
) -> RequestOut:
    """Files through `tool_requests.file`, the function POST /tool-requests calls, so the rate
    limiting, field caps and attribution live in one place; the bearer (when the session has one)
    turns into who-asked on the stored row."""
    from .application import tool_requests as tool_requests_app
    from .routers.catalog import _provider_display

    grant = await _grant(_bearer(ctx))
    try:
        async with session_maker() as db:
            body = await tool_requests_app.file(
                db, tool_requests_app.ToolRequestIn(capability=capability, note=note, source="mcp"),
                client_ip=_caller_ip.get() or "?", credential=grant.credential, session_cookie="",
                provider_display=_provider_display)
    except tool_requests_app.Refused as exc:
        body = {"detail": exc.detail}
    return body


@_compact_team_tool(
    description=(
        "One endpoint in full: its parameters, the exact price per call, whether treg serves it on "
        "its own key, and the other providers that answer the same capability - with the success "
        "rate and speed treg has measured across real calls. Use this when a search row has no "
        "call_template, when price_varies is true and you need pricing details or a routing plan, "
        "or when you need optional parameters or the full provider ranking."
    ),
    annotations=_READS,
)
async def catalog_get(
    endpoint_id: str, ctx: Context,
    limit: Annotated[int | None, Field(ge=1, le=200, description=(
        "For a routed `treg.` tool: how many providers to list. Default: the first few."))] = None,
) -> TeamCatalogGetOut:
    return await _catalog_get_impl(endpoint_id, ctx, limit=limit)


def _mcp_argument_slots(template: catalog_store.CallTemplateParts, *, media: bool = False) -> tuple[str, str]:
    reads_query = template.method in _PARAMS_AS_QUERY
    body = "body" if media or reads_query or template.query_params else "params"
    return "params" if reads_query else "query", "form" if template.body_type == "multipart" else body


def _mcp_call_template(ep: dict[str, Any], your_values: dict[str, Any] | None = None, *,
                       variant: str = "", media: bool = False, response_fields: list[str] | None = None) -> str:
    template = catalog_store.call_template_parts(ep, your_values, merge_path_params=True)
    args: dict[str, Any] = {"endpoint_id": call_variant.spell(ep["id"], variant)}
    if template.authorization_method:
        args["authorization_method"] = template.authorization_method

    method, query, body = template.method, template.query_params, template.body
    query_slot, body_slot = _mcp_argument_slots(template, media=media)
    if query:
        args[query_slot] = query
    if template.body_type == "multipart":
        files = template.files
        if body is not None:
            args["form"] = {name: value for name, value in body.items() if name not in files}
        if files:
            args["uploads"] = [
                {"name": name, "filename": spec["filename"], "content_type": spec["content_type"],
                 "data_base64": "<base64 file contents>"}
                for name, spec in files.items()
            ]
    elif body is not None and method not in ("GET", "HEAD"):
        args[body_slot] = catalog_store.unflatten_dotted(body)
    headers = dict(template.headers)
    if media and (tested := (ep.get("test_request") or {}).get("headers")):
        headers = {**headers, **tested}
    if headers:
        args["headers"] = headers
    if response_fields is not None and not media:
        args["response_fields"] = list(response_fields)
    return json.dumps(args, separators=(",", ":"), ensure_ascii=False)


_CATALOG_GET_SIBLING_LIMIT = 10


def _cap_siblings(siblings: list[dict[str, Any]], *, ranked: bool) -> tuple[list[dict[str, Any]], int | None]:
    """Keep the leading alternatives and every routed option for this capability."""
    total = len(siblings)
    limit = _CATALOG_GET_SIBLING_LIMIT
    if total <= limit:
        return siblings, None
    if not ranked:
        siblings = sorted(siblings, key=lambda row: row.get("kind") != "routed")
    while limit < total and siblings[limit].get("kind") == "routed":
        limit += 1
    return siblings[:limit], total


def _compact_siblings(siblings: list[dict[str, Any]], cat: catalog_store.Catalog) -> list[dict[str, Any]]:
    fields = ("id", "provider", "name", "kind", "hub", "status", "status_note",
              "superseded_by", "verified", "estimated")
    out = []
    for sibling in siblings:
        item = {key: sibling[key] for key in fields if sibling.get(key) is not None}
        if not (sibling.get("hub") or sibling.get("kind") == "hub") and "platform_eligible" in sibling:
            item["platform_eligible"] = sibling["platform_eligible"]
        cost = sibling.get("cost")
        if quote := catalog_store.quote_cost(cost):
            item["cost"] = {key: value for key, value in quote.items() if value is not None}
        if (usd := cat.advertised_usd(cost)) is not None:
            item["usd"] = usd
        if observed := {key: value for key, value in (sibling.get("observed") or {}).items()
                        if value is not None}:
            item["observed"] = observed
        if reviews := sibling.get("reviews"):
            item["reviews"] = reviews
        out.append(item)
    return out


def _compact_routing(routing: dict[str, Any]) -> dict[str, Any]:
    compacted = dict(routing)
    if isinstance(compacted.get("plan"), list):
        compacted["plan"] = [
            {k: v for k, v in row.items() if v is not None} if isinstance(row, dict) else row
            for row in compacted["plan"]
        ]
    return compacted


def _mcp_catalog_hints(out: dict[str, Any], raw_ep: dict[str, Any]) -> list[str]:
    action = ""
    tool = "call_media" if _uses_call_media(raw_ep) else "call"
    if _caller_end_user.get() is None:
        action = f"check `my_tools` first and ask the user to connect {raw_ep['provider']} if needed"
    auth = catalog_store.provider_auth_hint(raw_ep, own_credential_action=action)
    primary = f"Pass the JSON in `call_template` as arguments to `{tool}` ({auth})."
    if (out.get("routing") or {}).get("plan"):
        ceiling = "`max_cost_usd`" if tool == "call" else "`X-Treg-Route-Max-Cost` in `headers`"
        primary += f" Set a USD ceiling with {ceiling}. Pass other routing controls in `headers`."
    hints_out = [primary]
    if overflow := catalog_store.overflow_billing_hint(raw_ep["provider"], out):
        hints_out.append(overflow)
    return hints_out


def _capture_catalog_get(
    out: CatalogGetOut | None, *, outcome: str, status_code: int | None, started: float,
    host: tuple[str, str], token: str, team_slug: str | None,
    cat: catalog_store.Catalog, raw_ep: dict[str, Any] | None, variant: str | None,
    arms: output_experiments.Arms, call_template_variant: str | None = None, plan_count: int | None = None,
    requested_limit: int | None = None, routed_providers_truncated: bool | None = None,
    siblings_eligible: bool = False,
) -> None:
    if not analytics.enabled():
        return
    try:
        props = discovery_events.get_properties(
            outcome=outcome, status_code=status_code, body=out, started=started, cat=cat, raw_ep=raw_ep,
            variant=variant, call_template_variant=call_template_variant if out and raw_ep else None,
            requested_limit=requested_limit, routed_providers_truncated=routed_providers_truncated,
            siblings_eligible=siblings_eligible)
        if plan_count is not None:
            props["routing_plan_count"] = plan_count
        discovery_events.capture(discovery_events.GET_EVENT, token, _asker(token, host, team_slug, arms),
                                 props)
    except Exception:  # noqa: BLE001
        pass


def _catalog_recovery_visible(ep: dict) -> bool:
    return not (ep.get("status") or oauth_providers.is_paused(ep.get("provider")))


def _paused_catalog_alternative(cat: catalog_store.Catalog, ep: dict) -> dict | None:
    capability = ep.get("capability")
    parent = catalog_store.routed_parent(cat, capability) if catalog_store.routed_discovery_on() else None
    if parent is not None and _catalog_recovery_visible(parent) and any(
        (child := cat.by_id.get(endpoint_id)) is not None and _catalog_recovery_visible(child)
        for endpoint_id in parent.get("routed_children") or ()
    ):
        return parent
    siblings = [
        (row, 0.0) for row in cat.for_capability(capability)
        if row.get("kind") != "routed" and _catalog_recovery_visible(row)
    ]
    if not siblings:
        return None
    return catalog_store.rerank(siblings, {}, cat)[0][0]


async def _endpoint_answer(endpoint_id: str, reader: CatalogReader, *,
                           include_daily_free: bool = True) -> tuple[int, Any]:
    """`GET /catalog/endpoints/{endpoint_id}`'s status and body for `reader`, as JSON values."""
    from .routers.catalog import endpoint_answer
    from .routers.sponsored import callers_of

    try:
        async with session_maker() as db:
            answer, _ = await endpoint_answer(endpoint_id, reader, _app().state.endpoint_observation_reader, db,
                                              callers_of(_app()), include_daily_free=include_daily_free)
    except HTTPException as exc:
        return exc.status_code, {"detail": exc.detail}
    return 200, jsontext.scrub_surrogates(jsonable_encoder(answer))


@_db_tool
async def _catalog_get_impl(
    endpoint_id: str, ctx: Context | None, *, limit: int | None = None
) -> CatalogGetOut:
    """The endpoint route's answer (`routers.catalog.endpoint_answer`) rather than the store's
    record: that answer carries the observed reliability figures and the capability siblings, and
    those come from the database. It is shaped in the caller's output `arms`."""
    started = time.monotonic()
    token = _bearer(ctx) if ctx is not None else ""
    host = _caller_host.get() if ctx is not None else ("", "")
    arms = output_experiments.arms(token)
    cat = catalog_store.load()
    base, variant = call_variant.read(endpoint_id)
    raw_ep = cat.by_id.get(base)
    team_slug = template_variant = plan_count = routed_truncated = None
    siblings_eligible = False

    def finish(out: CatalogGetOut, outcome: str, status_code: int | None = None) -> CatalogGetOut:
        _capture_catalog_get(
            out, outcome=outcome, status_code=status_code, started=started,
            host=host, token=token, team_slug=team_slug, cat=cat, raw_ep=raw_ep, variant=variant, arms=arms,
            call_template_variant=template_variant, plan_count=plan_count,
            requested_limit=limit, routed_providers_truncated=routed_truncated,
            siblings_eligible=siblings_eligible,
        )
        return out

    if raw_ep is not None and oauth_providers.is_paused(raw_ep.get("provider")):
        # `provider` is a dict in this schema, so the typed code rides in `error`, the words in `detail`.
        paused: CatalogGetOut = {
            "error": "provider_paused",
            "detail": oauth_providers.paused_message(raw_ep["provider"]),
        }
        if alternative := _paused_catalog_alternative(cat, raw_ep):
            paused["hints"] = [f"Try catalog_get(endpoint_id={alternative['id']!r}) for the same capability."]
        return finish(paused, "paused")
    try:
        grant = await _grant(token) if token else _Grant("")
        slug = grant.team
        if token and raw_ep is not None and (raw_ep.get("team_label") or raw_ep.get("caller_email")):
            # Name the team, so a person signed in to several teams still gets its own values
            # (`your_values`): an identity token alone does not say which team is asking.
            _, resolved, problem = await _resolve_org(grant)
            if resolved and not problem:
                slug = resolved
        team_slug = slug or None
        meta = _inbound_meta(ctx) if ctx is not None else {}
        reader = CatalogReader(token=grant.credential, org=slug, end_user=_caller_end_user.get() is not None,
                               tagged=any(value.strip() for value in meta.values()))
        status_code, out = (await _endpoint_answer(endpoint_id, reader, include_daily_free=True)
                            if _plain_id(base) else (404, None))
    except Exception:
        _capture_catalog_get(
            None, outcome="error", status_code=None, started=started,
            host=host, token=token, team_slug=team_slug, cat=cat, raw_ep=raw_ep, variant=variant, arms=arms,
            requested_limit=limit,
        )
        raise
    if status_code == 404:
        near = catalog_store.near_ids(base, cat, keep=_catalog_recovery_visible)
        search = 'catalog_search(query="<what you want to do>") to find the endpoint id.'
        return finish({
            "error": f"unknown endpoint {endpoint_id!r}",
            "hints": [f"did you mean {', '.join(near)}? Otherwise use {search}" if near else f"Use {search}"],
            "did_you_mean": near,
        }, "unknown", 404 if out is not None else None)
    if status_code != 200:
        fields = out if isinstance(out, dict) else {"detail": out}
        error, detail = fields.get("error"), fields.get("detail")
        if isinstance(detail, dict):
            error = error or detail.get("error")
            detail = detail.get("detail") or detail.get("message")
        failure: CatalogGetOut = {
            "error": error if isinstance(error, str) and error else f"catalog request failed ({status_code})",
        }
        if isinstance(detail, str):
            failure["detail"] = detail
        return finish(failure, "error", status_code)
    if skill := out.get("skill"):
        return finish({"skill": skill, "hints": [catalog_views.SKILL_NOTE]}, "ok", 200)
    # Lifted onto the result so the schema advertises it: the direct price is not the only price
    # a "free" endpoint can bill.
    ep = (out.get("endpoint") or {}) if isinstance(out, dict) else {}
    shown = price_arms.CONTROL
    if isinstance(ep, dict) and ep.get("id") and ep.get("kind") != "hub":
        costs = await _routed_costs(arms, catalog_views.priced_routed_ids(out))
        shown = catalog_views.endpoint_prices(out, arms, costs, limit=limit)
    # The route's `daily_free` carries the CLI's call line; MCP says it as `call_template` instead.
    offer = ep.pop("daily_free", None) if isinstance(ep, dict) else None
    handoff = arms.get("mcp_free_handoff") == "handoff"
    if isinstance(offer, dict):
        ep["daily_free"] = {key: offer[key] for key in ("left", "limit", "sponsored_by", "call_max_usd",
                                                         "unavailable_until") if key in offer}
        price = shown.row_price(ep["id"], catalog_views.cost_usd(ep.get("cost")))
        if handoff:
            out["daily_free"] = catalog_views.daily_free(offer, price)
            if (cap := offer.get("call_max_usd")) is not None:
                out["daily_free"] += f". Free calls cover up to ${cap:g} per request."
        else:
            out["daily_free"] = catalog_views.daily_free_terms(offer, price)
    if isinstance(ep, dict):
        # Same quote catalog_search already leads with, so an agent that inspects by id
        # does not fall back to the per-record `cost.usd` slice on a grouped credit.
        out["usd_per_call"] = cat.advertised_usd(ep.get("cost"))
        if shown.active:
            out["endpoint"] = ep = price_arms.with_price(ep, catalog_views.endpoint_price(out, shown), after="cost")
        if ep.get("overflow_price_usd") is not None:
            out["overflow_price_usd"] = ep["overflow_price_usd"]
            out["overflow_price_unit"] = ep.get("overflow_price_unit")
            out["overflow_via"] = ep.get("overflow_via")
        if raw_ep is not None:
            ep.pop("call_template", None)
    if isinstance(out, dict):
        ranked = bool(out.pop("siblings_ranked", None))
        if raw_ep is not None and "call_template" in out:
            shown_ep = raw_ep
            if isinstance(offer, dict):
                template_variant = call_variant.SPONSORED if daily_free.available_now(offer) else None
            elif variant == call_variant.SPONSORED and daily_free.priced_at_zero(raw_ep):
                template_variant, shown_ep = call_variant.SPONSORED, catalog_store.zero_price_example(raw_ep)
            out["call_template"] = _mcp_call_template(
                shown_ep, ep.get("your_values") if isinstance(ep, dict) else None,
                media=_uses_call_media(raw_ep), variant=template_variant or "",
                response_fields=_template_response_fields(cat, raw_ep, arms),
            )
        if (out.get("routing") or {}).get("plan"):
            out.pop("siblings", None)
            out["routing"] = _compact_routing(out["routing"])
        elif isinstance(out.get("siblings"), list):
            siblings = out["siblings"]
            capped, total = _cap_siblings(siblings, ranked=ranked)
            siblings_eligible = len(capped) < len(siblings)
            if arms.get("mcp_get_siblings") == "cap_10":
                siblings = capped
                if total is not None:
                    out["siblings_total"] = total
            out["siblings"] = _compact_siblings(siblings, cat)
        hints = _mcp_catalog_hints(out, raw_ep) if raw_ep is not None and "call_template" in out else []
        if isinstance(offer, dict) and handoff:
            if until := offer.get("unavailable_until"):
                note = f":free is paused until {until[11:16]} UTC."
            elif daily_free.used_up(offer):
                note = "Daily free calls are used up. The call_template is paid."
            else:
                note = f'Use endpoint_id "{raw_ep["id"]}:free" while daily free calls remain.'
            hints.insert(0, f"{note} {_DAILY_FREE_APPROVAL}")
        elif isinstance(offer, dict) and offer.get("unavailable_until"):
            hints.insert(0, catalog_views.pause_hint(offer))
        elif isinstance(offer, dict) and daily_free.used_up(offer):
            hints.append("No daily free calls are available right now, so its call_template is the paid call: "
                         f'try endpoint_id "{raw_ep["id"]}:free" again later.')
        elif isinstance(offer, dict):
            hints.append(f'Its call_template says endpoint_id "{raw_ep["id"]}:free": a few calls a day at no '
                         "cost. Once used up, call the same id without :free at its listed price.")
        elif variant == call_variant.SPONSORED:
            hints.append(daily_free.zero_price_hint(raw_ep) if template_variant else daily_free.not_offered_hint(base))
        if ("call_template" in out and raw_ep is not None
                and raw_ep.get("kind") == "routed" and raw_ep.get("capability")):
            cap = raw_ep["capability"]
            if default := route_rules_app.default_text(cap):
                hints.append(call_variant.default_hint(raw_ep["id"], *default, mcp=True))
            hints.extend(call_variant.route_hint(raw_ep["id"], v, *route_rules_app.offer_text(cap, v), mcp=True)
                         for v in route_rules_app.offered(cap))
        siblings = out.get("siblings") or []
        if siblings:
            top = siblings[0]
            if top.get("kind") == "routed":
                hints.append(f"Top alternative: catalog_get(endpoint_id={top['id']!r}) "
                             "(treg selects a provider and falls back automatically).")
            elif raw_ep is not None:
                hints.append(f"Top alternative: catalog_get(endpoint_id={top['id']!r}) ({top.get('provider', '')})")
        if hints:
            out["hints"] = hints
        if (plan := (out.get("routing") or {}).get("plan")):
            plan_count = len(plan)
            out, routed_truncated = _routed_page(out, limit=limit, shown=shown)
    return finish(out, "ok", status_code)


def _routed_page(out: dict[str, Any], *, limit: int | None,
                 shown: price_arms.Prices) -> tuple[CatalogGetOut, bool]:
    """A routed tool as `treg catalog get` prints it, in the fields of this tool's schema: what to
    send, what comes back and the price, without the plan's workings."""
    page, _ = catalog_views.endpoint(out, access=None, pinned=lambda _: None, limit=limit, base_url="",
                                     shown=shown)
    skip = {"call", "call_note", "daily_free"}
    for variant in catalog_views.ROUTE_VIEW_VARIANTS:
        skip.update((f"call_{variant}", f"call_{variant}_note"))
    endpoint = {key: [{k: v for k, v in row.items() if v is not None} for row in value]
                if key in ("params", "routes", "not_routed") else value
                for key, value in page.items() if value is not None and key not in skip}
    if offer := out["endpoint"].get("daily_free"):
        endpoint["daily_free"] = offer
    routing, hints = out["routing"], list(out.get("hints") or [])
    if more := catalog_views.more_providers(routing, limit):
        hints.append(f"catalog_get(endpoint_id={endpoint['id']!r}, limit={more.limit}) "
                     f"{'also ' if more.also else ''}lists {more.what}.")
    hints.append(f"Routing headers, such as choosing providers: {get_settings().public_url.rstrip('/')}/routing.md")
    payload: TeamCatalogGetOut = {"endpoint": endpoint, "hints": hints,
                                  **({"call_template": out["call_template"]} if "call_template" in out else {}),
                                  **({"daily_free": out["daily_free"]} if out.get("daily_free") else {})}
    return payload, more is not None



MAX_COST_USD_DESCRIPTION = (
    "Per-call USD ceiling on metered calls. Use a finite, strictly positive number (> 0). "
    "Do not also set `X-Treg-Route-Max-Cost` in `headers`."
)

CALL_RESPONSE_FIELDS_DESCRIPTION = (
    'Keep only these paths in this 2xx JSON reply, e.g. ["items[].title","items[].url"] '
    "(up to 20, call_result syntax). projection.missing_fields lists unmatched paths. If none match, "
    "you get the full body. Item positions, price and stored copy stay unchanged. "
    "Put a provider's own fields parameter in params, query, or body."
)


def _projection_refusal(endpoint_id: str, response_fields: Any) -> TeamCallOut | None:
    try:
        jsonshape.validate_projection(response_fields, None)
    except ValueError as exc:
        msg = str(exc)
        if msg.startswith("fields "):
            msg = "response_fields " + msg[len("fields "):]
        hint = "nothing was sent or charged. Use a list of call_result paths or omit response_fields."
        if isinstance(response_fields, (str, dict)) or (isinstance(response_fields, list) and any(
                isinstance(path, str) and any(c in path for c in ",(){}") for path in response_fields)):
            hint += " For a provider's own fields parameter, put it in params, query, or body."
        return {"error": msg, "endpoint_id": endpoint_id, "hint": hint}
    return None


@_compact_team_tool(
    annotations=_CALLS,
    description=(
        "Call something through treg. "
        "`params` is the request body for a POST (an object, or an "
        "ARRAY when the endpoint's body is one: DataForSEO live routes take a one-element array, "
        "`[{...task...}]`, and reject any extra element instead of batching it) and the query "
        "string for a GET. Either a CATALOG endpoint by its id (from catalog_search), or "
        "one of THIS TEAM'S own tools as '<tool-name>/<path>' (from my_tools) — e.g. "
        "'render/v1/services' — or a HUB tool by its id '<team-slug>.<name>' (a maker's tool made of "
        "tools; `params` are its inputs, see catalog_get for them). treg injects the credential "
        "server-side. You get JSON or text, or the type and size of a binary response. "
        "For raw audio use `call_media`. Catalog calls on treg's key are metered "
        "from the team's prepaid balance; a team's own tool is never metered. Use pricing from "
        "catalog_search or catalog_get. "
        f"{_SEARCH_CALL_GUIDANCE}\n\n"
        "`idempotency_key`: pass the SAME key when you are repeating a call whose answer you did "
        "not receive — a timeout, a dropped connection, an error on your side after the request "
        "went out. treg returns the stored answer, does not call the provider again, and charges "
        "nothing the second time; the result carries `replayed: true`. Use a NEW key (or none) for "
        "genuinely new work, even when the parameters are identical: repeating a search to see "
        "what changed is a new call, not a retry, and reusing the key would hand you the old answer. "
        "Reusing one key for a DIFFERENT request is refused rather than answered. If a call timed "
        "out on your side and you sent no key, do not call again: `call_result` lists the team's "
        "latest calls and returns a finished call's stored answer.\n\n"
        "For requests `params` can't express, the explicit slots mirror the CLI's flags: `query` "
        "is ALWAYS the query string (a list value expands to repeated keys), `body` is ALWAYS the "
        "request body (object/array → JSON; a STRING is sent raw, with `content_type` naming what "
        "it is — sniffed as application/json when it parses as JSON). Use `max_cost_usd` to set "
        "a USD ceiling on metered calls. If the estimate exceeds it, treg returns 402 before "
        "charging the team's balance. Calls on a team's own key are unmetered. Use `headers` "
        "for other routing controls and upstream headers like Google Ads' login-customer-id. "
        "Injected credentials always win over caller headers. Use `query` + `body` "
        "together for endpoints that split a POST across both (Bright Data's ?dataset_id=… + array "
        "body, or POST pathParams). Giving `body` implies POST. For multipart requests, put "
        "ordinary fields in `form` and files in `uploads` as objects with `name`, `filename`, "
        "`content_type`, and `data_base64`.\n\n"
        "Query values are sent the way HTTP spells them: booleans as `true`/`false`, nested "
        "objects as compact JSON. A null query value is OMITTED from the query string — if an "
        "upstream distinguishes an absent parameter from an empty one, send the empty string "
        "explicitly rather than null."
    ),
)
async def call(endpoint_id: str, params: dict | list | None = None,
               method: str | None = None, idempotency_key: str | None = None,
               query: dict | None = None, body: dict | list | str | None = None,
               headers: dict | None = None, content_type: str | None = None,
               form: dict | None = None, uploads: list[dict] | None = None,
               authorization_method: str | None = None,
               max_cost_usd: Annotated[StrictFloat | None, Field(description=MAX_COST_USD_DESCRIPTION)] = None,
               prior: Annotated[Any, Field(description=PRIOR_DESCRIPTION)] = None,
               response_fields: Annotated[Any, WithJsonSchema({
                   "anyOf": [{"type": "array", "items": {"type": "string"}, "maxItems": jsonshape.MAX_FIELDS},
                             {"type": "null"}],
                   "default": None, "description": CALL_RESPONSE_FIELDS_DESCRIPTION,
               })] = None,
               ctx: Context = None) -> TeamCallOut:  # type: ignore[assignment]
    # `prior` takes any value and is parsed here, so a malformed one (a string, a list, a bad
    # field) is dropped rather than failing argument validation for the call it rides on.
    if prior is not None and _shows_prior(ctx.headers if ctx else None, _client_name(ctx)):
        try:
            parsed = PriorReviewIn.model_validate(prior)
        except ValidationError:
            _capture_review(_bearer(ctx), "prior", prior, _ToolUsage(outcome="validation_error"))
            parsed = None
        if parsed is not None:
            _start_prior(parsed, _bearer(ctx))
    return await _call_impl(
        endpoint_id, params=params, method=method, idempotency_key=idempotency_key,
        query=query, body=body, headers=headers, content_type=content_type,
        form=form, uploads=uploads,
        authorization_method=authorization_method, max_cost_usd=max_cost_usd, ctx=ctx,
        response_fields=response_fields,
    )


PRIOR_CLIENT = "mcp-prior"  # the review's `client`: tells these reviews from the review tool's
PRIOR_TIMEOUT_S = 10
# Running prior reviews: held so the loop does not drop them, removed as each finishes.
_PRIOR_TASKS: set[asyncio.Task] = set()


def _start_prior(prior: "PriorReviewIn", token: str) -> None:
    """Submit the review in the background: the call it rode on never waits for it."""
    task = asyncio.create_task(_submit_prior(prior, token))
    _PRIOR_TASKS.add(task)
    task.add_done_callback(_PRIOR_TASKS.discard)


async def _submit_prior(prior: "PriorReviewIn", token: str) -> None:
    body = {"call_id": prior.call_id, "usefulness": prior.usefulness}
    if prior.reason:
        body["reason"] = prior.reason
    if prior.rows:
        body["rows"] = [row.model_dump(exclude_none=True) for row in prior.rows]
    try:
        with _review_submission(token, "prior", body) as usage:
            async with asyncio.timeout(PRIOR_TIMEOUT_S):
                await _record_feedback(token, feedback_app.ReviewIn, body, feedback_app.review_from,
                                       client=PRIOR_CLIENT, usage=usage)
    except Exception as exc:  # noqa: BLE001 - prior reviews are best-effort
        logging.getLogger("treg.mcp").info("prior review not recorded (%s)", type(exc).__name__)


_IDEMPOTENCY_KEY_MAX = 200  # the server keeps this many characters (application/call/idempotency.py)


def _header_idempotency_key(key: str) -> str:
    """The caller's key as an HTTP header value.

    A header value is ASCII, and the client's header block refused anything else, so a key built
    from an accented keyword failed the whole tool call before any request. An ASCII key travels
    unchanged, exactly as before. A non-ASCII key is percent-encoded as UTF-8: deterministic, so
    repeating the same key still finds the stored answer. When the encoding outgrows what the server
    keeps, a digest of the whole key stands in, so two long keys with a common prefix stay distinct.
    """
    if key.isascii():
        return key[:_IDEMPOTENCY_KEY_MAX]
    encoded = quote(key, safe=_HEADER_SAFE)
    if len(encoded) <= _IDEMPOTENCY_KEY_MAX:
        return encoded
    return "sha256:" + hashlib.sha256(key.encode()).hexdigest()


_HEADER_SAFE = "".join(chr(c) for c in range(0x20, 0x7F) if chr(c) != "%")


@org_traffic.mcp_adapter("call")
async def _call_impl(endpoint_id: str, params: dict | list | None = None,
                     method: str | None = None, idempotency_key: str | None = None,
                     query: dict | None = None, body: dict | list | str | None = None,
                     headers: dict | None = None, content_type: str | None = None,
                     form: dict | None = None, uploads: list[dict] | None = None,
                     authorization_method: str | None = None,
                     max_cost_usd: float | None = None,
                     ctx: Context = None, *, response_fields: Any = None) -> TeamCallOut:
    if (entered := _call_tool_entered.get()) is not None:
        entered[0] = True
    started = time.monotonic()
    token = _bearer(ctx) if ctx else ""
    refused = partial(_capture_call_refused, tool="call", started=started,
                      token=token, raw_endpoint_id=endpoint_id, host=None if ctx else ("", ""))
    if not token:
        refused("missing_token")
        return _need_token()
    if _leaves_route(endpoint_id):
        refused("unsafe_endpoint_id")
        return _UNSAFE_ID_ERROR | {"endpoint_id": endpoint_id}
    endpoint_id, _, inline = endpoint_id.partition("?")
    try:
        endpoint_id, variant = call_variant.split(endpoint_id)
    except call_variant.UnknownVariant as unknown:
        refused("unknown_call_variant")
        return {"error": str(unknown), "endpoint_id": endpoint_id}
    asked_variant = variant
    headers, variant, conflict = _route_headers(endpoint_id, headers, variant)
    if conflict:
        refused("route_variant_conflict")
        return {"error": conflict, "endpoint_id": endpoint_id}

    # BOTH halves answer here, exactly as `treg call` does: `/call/{rest}` resolves a team's own tool
    # first and falls back to a catalog id, so an org tool always wins over the catalog. Refusing
    # anything absent from the catalog would make `my_tools` a list the agent could see and never call.
    cat = catalog_store.load()
    ep = cat.by_id.get(endpoint_id)
    # A hub tool (a maker's tool made of tools, `<team-slug>.<name>[@N]`) is neither a catalog id
    # nor `<tool>/<path>`; the server resolves it last on /call/. Let it through as a POST with
    # the inputs as the JSON body.
    from .application import hub as hub_app
    is_hub = (ep is None and hub_app.enabled()
              and hub_app.is_hub_id_shape(endpoint_id))
    if ep is None and public_skills.named(endpoint_id) is not None:
        refused("skill_called")
        return {"error": f"{endpoint_id!r} is a skill, not a tool",
                "hint": f'read it with catalog_get(endpoint_id="{endpoint_id}"), then follow its steps'}
    if ep is None and not is_hub and "/" not in endpoint_id:
        near = catalog_store.near_ids(endpoint_id, cat, keep=_catalog_recovery_visible)
        refused("unknown_endpoint", did_you_mean_count=len(near))
        return {"error": f"unknown endpoint {endpoint_id!r}",
                "hint": (f"did you mean {', '.join(near)}? Otherwise use catalog_search to find the endpoint id."
                         if near else
                         "use catalog_search for a catalog id, or my_tools then "
                         "'<tool-name>/<path>' for one of this team's own tools"),
                "did_you_mean": near}

    # `body` implies POST — curl's convention, and the CLI's: catalog endpoints reject a method
    # mismatch, so making `body` just work beats asking the caller to repeat what the catalog knows.
    method, reads_query = _call_method(method, ep, body, is_hub)

    # `params` keeps its method-based role (query on GET, body on POST); the explicit `query` and
    # `body` slots express the shapes that role can't — a POST that needs BOTH a body and a query
    # string (Bright Data's ?dataset_id=… + array body), a raw non-JSON body, an extra upstream
    # header. When an explicit slot is given, `params` must not also claim the same position —
    # refused loudly rather than silently merged, because a silent merge sends a wrong request.
    if body is not None and params is not None and not reads_query:
        refused("body_params_conflict")
        out_err: dict[str, Any] = {"error": "give the request body as `body` OR `params`, not both",
                                   "endpoint_id": endpoint_id}
        if form is not None or uploads:
            out_err["hint"] = _MULTIPART_INPUT_HINT
        elif ep is not None:
            out_err["hint"] = _catalog_input_hint(ep, method, body_conflict=True)
        else:
            out_err["hint"] = "Combine the request body in `body` and omit `params`."
        return out_err
    if query is not None and params is not None and reads_query:
        refused("query_params_conflict")
        out_err = {"error": "give the query string as `query` OR `params`, not both",
                   "endpoint_id": endpoint_id}
        out_err["hint"] = "Merge all path and query parameters into `params={...}` and omit `query`."
        return out_err
    if reads_query and isinstance(params, list):
        refused("query_params_list")
        out_err = {"error": "this endpoint takes query parameters, so `params` must be an "
                            "object, not a list", "endpoint_id": endpoint_id}
        hint = _QUERY_INPUT_HINT
        if ep is not None and _call_body_kind(ep) == "array":
            hint += " Send the array body in `body=[...]`."
        out_err["hint"] = hint
        return out_err
    if (form is not None or uploads) and (body is not None or (params is not None and not reads_query)):
        refused("multipart_conflict")
        out_err = {"error": "give a multipart request as `form`/`uploads`, not together with body or params",
                   "endpoint_id": endpoint_id}
        out_err["hint"] = _MULTIPART_INPUT_HINT
        return out_err

    query_pairs, the_body = _call_inputs(ep, inline, reads_query, params, query, body)
    # Caller headers relay to the upstream exactly as the CLI's --header does (Google Ads'
    # login-customer-id is the canonical need) — with treg's own auth/routing headers filtered so
    # the tool's semantics stay unambiguous: the bearer on the MCP request IS the identity, and
    # idempotency travels via its own argument. Injected credentials always win server-side.
    # `x-treg-meta` joins the filtered set: caller tags decide who gets billed and budgeted, so they
    # must come from the TRANSPORT (the builder's backend, below) and never from a tool argument the
    # model fills in — a model that omits it mid-chain drops that spend out of its user's invoice.
    extra_headers = {k: str(v) for k, v in (headers or {}).items()
                     if k.lower() not in ("x-treg-token", "x-treg-org", "authorization",
                                          "idempotency-key", "x-treg-meta", "x-treg-hints",
                                          "x-treg-authorization-method", "x-treg-end-user",
                                          "x-treg-mcp-caller", "x-treg-mcp-client", "x-treg-mcp-user-agent")}
    if authorization_method:
        extra_headers["X-Treg-Authorization-Method"] = authorization_method
    if max_cost_usd is not None:
        if isinstance(max_cost_usd, bool) or not math.isfinite(max_cost_usd) or max_cost_usd <= 0:
            refused("invalid_max_cost")
            out_err = {"error": "max_cost_usd must be a finite positive number", "endpoint_id": endpoint_id}
            out_err["hint"] = ("Omit `max_cost_usd` for no ceiling, or pass a positive USD amount "
                               "such as 0.05. Nothing was sent.")
            return out_err
        ceiling = repr(float(max_cost_usd))
        ceiling_header = "X-Treg-Route-Max-Cost"
        for name, value in extra_headers.items():
            if name.lower() == ceiling_header.lower():
                try:
                    if Decimal(value) == Decimal(ceiling):
                        continue
                except InvalidOperation:
                    pass
                refused("max_cost_conflict")
                return {"error": f"max_cost_usd conflicts with the {ceiling_header} header",
                        "endpoint_id": endpoint_id}
        extra_headers = {name: value for name, value in extra_headers.items()
                         if name.lower() != ceiling_header.lower()}
        extra_headers[ceiling_header] = ceiling
    if response_fields is not None and (invalid := _projection_refusal(endpoint_id, response_fields)):
        refused("invalid_projection")
        return invalid
    if isinstance(the_body, str):
        # Raw string body: explicit content_type > caller Content-Type > JSON sniff > text/plain
        # (upstreams requiring application/json reject JSON labelled text/plain).
        ctype_name = "content-type"
        ctype = content_type.strip() if content_type else None
        for name in list(extra_headers):
            if name.lower() == "content-type":
                value = extra_headers.pop(name).strip()
                if not ctype and value:
                    ctype_name, ctype = name, value
        if not ctype:
            try:
                json.loads(the_body)
                ctype = "application/json"
            except ValueError:
                ctype = "text/plain"
        extra_headers[ctype_name] = ctype

    # Resolve the team the same way `balance`/`my_tools` do BEFORE spending anything: a
    # multi-team identity token otherwise reaches /call and bounces off its raw
    # "choose an org (send X-Treg-Org)" 400 — a header hint an MCP caller cannot act on.
    # `_resolve_org` honours the pinned/active team and, when there genuinely is no answer,
    # NAMES the teams so the agent can ask the human.
    grant = await _call_grant(token, method, endpoint_id, ctx=ctx, refused=refused, variant=variant)
    if isinstance(grant, dict):
        return grant
    slug = grant.team
    # Relay the caller tags off the MCP transport, the same way the call's origin is the MCP
    # request's address. A builder proxying MCP sets this header once per session on their own HTTP
    # client; the model never sees it, so it cannot be forgotten or invented.
    inbound_meta = (ctx.headers or {}).get("x-treg-meta") or (ctx.headers or {}).get("X-Treg-Meta")
    if inbound_meta:
        extra_headers["X-Treg-Meta"] = str(inbound_meta)
    if idempotency_key:
        # Straight through to the header the API already honours. Deliberately the CALLER's key
        # and never derived from the request: two identical searches an hour apart are new work,
        # not a retry, and a server-invented key would hand back the stale answer — a 24-hour
        # cache wearing an idempotency badge.
        extra_headers["Idempotency-Key"] = _header_idempotency_key(idempotency_key)
    # The SAME route the CLI and the proxy use, so the tool ACL, deny rules, both daily caps,
    # the balance reserve and the settle all happen exactly once, in one place. params= is
    # only passed when there ARE pairs — see the inline-query gotcha above.
    kw: dict[str, Any] = {}
    if extra_headers:
        kw["headers"] = extra_headers
    if query_pairs:
        kw["params"] = query_pairs
    if the_body is not None:
        if isinstance(the_body, str):
            kw["content"] = the_body.encode()
        elif ep is not None and (ep.get("input") or {}).get("bodyType") == "form":
            # The endpoint declares its body as application/x-www-form-urlencoded. Encode the
            # dict as form data rather than JSON — upstreams that expect form reject JSON with
            # HTTP 415 "Unsupported media type" (e.g. JustOneAPI's weixin-search-article).
            kw["content"] = urlencode({k: str(v).lower() if isinstance(v, bool) else v
                                       for k, v in the_body.items()}, doseq=True).encode()
            extra_headers.setdefault("content-type", "application/x-www-form-urlencoded")
            if "headers" not in kw:
                kw["headers"] = extra_headers
        else:
            kw["json"] = the_body
    if form is not None or uploads:
        parts: list[tuple[str, tuple]] = []
        for name, value in (form or {}).items():
            values = value if isinstance(value, list) else [value]
            for item in values:
                if isinstance(item, (dict, list)):
                    rendered = json.dumps(item, separators=(",", ":"))
                elif isinstance(item, bool):
                    rendered = str(item).lower()
                else:
                    rendered = str(item)
                parts.append((str(name), (None, rendered)))
        total = 0
        for upload in uploads or []:
            if not isinstance(upload, dict):
                refused("upload_invalid", team_slug=slug)
                return {"error": "each upload must be an object", "endpoint_id": endpoint_id}
            name = str(upload.get("name") or "").strip()
            filename = str(upload.get("filename") or "upload.bin").strip()
            mime = str(upload.get("content_type") or "application/octet-stream").strip()
            encoded = upload.get("data_base64")
            if not name or not isinstance(encoded, str):
                refused("upload_invalid", team_slug=slug)
                return {"error": "each upload needs name and data_base64",
                        "endpoint_id": endpoint_id}
            try:
                data = base64.b64decode(encoded, validate=True)
            except (ValueError, binascii.Error):
                refused("upload_invalid", team_slug=slug)
                return {"error": f"upload {name!r} is not valid base64",
                        "endpoint_id": endpoint_id}
            total += len(data)
            if total > 30 * 1024 * 1024:
                refused("upload_too_large", team_slug=slug)
                return {"error": "multipart uploads may total at most 30 MiB",
                        "endpoint_id": endpoint_id}
            parts.append((name, (filename, data, mime)))
        kw["files"] = parts
    try:
        url = _call_url("/call", endpoint_id)
    except httpx.InvalidURL:
        refused("invalid_url", team_slug=slug)
        raise
    deadline_arm = "off"
    # The experiment covers calls that run the default order (`call_variant.DEFAULT_ROUTE`), however
    # they name it: no variant, the default's suffix, or its `X-Treg-Route`.
    route_sent = {str(v).strip().lower() for k, v in (headers or {}).items() if k.lower() == call_variant.ROUTE_HEADER}
    runs_default = asked_variant in (None, call_variant.DEFAULT_ROUTE) and route_sent <= {"", call_variant.DEFAULT_ROUTE}
    if (ep is not None and ep["id"] == _EMAIL_DEADLINE_ENDPOINT
            and runs_default):
        deadline_arm = _email_deadline_arm(token)
    budget_s = get_settings().mcp_email_deadline_s if deadline_arm == "treatment" else None
    reply = await _run_call(token, grant, mcp_calls.REQUESTS.build_request(method, url, **kw),
                            client_name="mcp",
                            invites=True, variant=variant,
                            **({"routed_async_wait_budget_s": budget_s} if budget_s is not None else {}))
    r, outcome = reply.response, reply.outcome
    if forward_refusal := outcome.get("forward_refusal"):
        refused(forward_refusal, team_slug=grant.team)

    out = _call_receipt(endpoint_id, reply)
    if deadline_arm in ("treatment", "control") and analytics.enabled() and not out.get("replayed"):
        route_outcome = r.headers.get("X-Treg-Route-Outcome")
        _capture_mcp_event("mcp_routed_deadline", token, {
            "arm": deadline_arm,
            "endpoint_id": _EMAIL_DEADLINE_ENDPOINT,
            "budget_s": budget_s,
            "elapsed_ms": _elapsed_ms(started),
            "status_code": r.status_code,
            "attempts": outcome.get("routed_attempts"),
            "served_by": r.headers.get("X-Treg-Served-By") or None,
            "async_polls": outcome.get("routed_async_polls", 0),
            "final_async_polls": outcome.get("routed_final_async_polls", 0),
            "async_skipped_budget": outcome.get("routed_async_skipped_budget", 0),
            "budget_exhausted": bool(outcome.get("routed_budget_exhausted")),
            "check_pending": bool(outcome.get("routed_check_pending")),
            "check_reason": outcome.get("routed_check_reason"),
            "route_outcome": route_outcome if route_outcome in ("hit", "weak", "miss", "pending", "error") else None,
            "hit": outcome.get("routed_hit"),
        }, source="mcp", team_slug=slug, host=None if ctx else ("", ""))
    out["body"] = _body(r, binary_size=reply.binary_size)
    if out.get("replayed"):
        out["hint"] = ("this is the stored answer from the earlier call with the same "
                       "idempotency_key — nothing was charged for it")
    # Set by /call/ on a METERED call only — a team's own key is never charged, and its absence
    # therefore means "not applicable" rather than "free".
    _apply_charge_receipt(out, r)
    _apply_async_receipt(out, r, out["body"], cat, ep)
    _apply_opted_out_receipt(out, r)
    # The relay disclosure. `/call/` says it in a header; an MCP client never sees headers, and an
    # agent reading `cost_usd` on a "free" endpoint needs it to explain the charge to the human.
    served_via = r.headers.get("X-Treg-Served-Via")
    if served_via:
        out["served_via"] = served_via
        if served_via.startswith("overflow:") and not out.get("hint"):
            provider = endpoint_id.split(".", 1)[0]
            out["hint"] = (f"served through the overflow relay ({served_via.removeprefix('overflow:')}) "
                           f"at its real price because treg's {provider} account is out; cost_usd is "
                           f"what the relay billed, not the catalog's direct price")
    blocked_invite = bool(out.get("hint"))
    _call_result_guidance(out, r, ep)
    # A 2xx whose body fails the provider's own success rule (a DataForSEO task status other than
    # 20000): the body is the provider's own words, but it is not an answer, and it may be billed.
    if upstream_failed := r.headers.get("X-Treg-Upstream-Failed"):
        out["upstream_failed"] = upstream_failed
        blocked_invite = True
        if not out.get("hint"):
            out["hint"] = (f"the provider answered 2xx but reported this request as failed "
                           f"({upstream_failed}); there is no result in the body, and cost_usd is "
                           f"what the attempt was charged")
    if raw_kind := r.headers.get("X-Treg-Hint"):
        # /call/ decides whether to invite (application/call/invite.py) and records that it did;
        # this surface renders the header, appending after any 2xx empty-result guidance.
        kind = raw_kind if raw_kind in (*_INVITATION_TOOLS, _CUSTOM_HINT) else "other"
        reason = None
        invite_hint = None
        rendered = False
        try:
            if not 200 <= r.status_code < 300:
                reason = "non_2xx"
            elif out.get("replayed"):
                reason = "replayed"
            elif upstream_failed:
                reason = "upstream_failed"
            elif blocked_invite:
                reason = "overflow" if served_via and served_via.startswith("overflow:") else "blocked_hint"
            elif _is_openai_client(ctx.headers if ctx else None, _client_name(ctx)):
                reason = "openai_client"
            elif kind == "review":
                if out.get("call_id"):
                    invite_hint = hints.review_hint(out["call_id"])
                else:
                    reason = "missing_call_id"
            elif kind in ("mark", _CUSTOM_HINT):
                invite_hint = r.headers.get("X-Treg-Hint-Text")
                if not invite_hint:
                    reason = "missing_hint_text"
            elif kind == "feedback":
                invite_hint = hints.HINT
            else:
                reason = "unknown_kind"
            if invite_hint:
                out["hint"] = f"{out['hint']} {invite_hint}" if out.get("hint") else invite_hint
                rendered = True
        finally:
            routine = rendered and kind in ("review", "feedback")
            weight = (analytics.sample_weight(get_settings().hint_event_sample_percent)
                      if routine else 1.0)
            if weight is not None:
                _capture_mcp_event("mcp_hint_rendered", token, {
                    "kind": kind,
                    "sample_weight": weight,
                    "call_ref": out.get("call_id"),
                    "rendered": rendered,
                    "reason": None if rendered else (reason or "error"),
                }, source="mcp", team_slug=slug, host=None if ctx else ("", ""))
    _call_refusal_guidance(out, reply, ep)
    _free_handoff_guidance(out, r, ep, tool="call", token=token, slug=slug)
    recovery = _call_recovery_guidance(out, r, ep, variant=asked_variant, headers=headers)
    if recovery is not None and ep is not None:
        error_code, slot_kind, has_reason = recovery
        try:
            _capture_mcp_event("mcp_call_recovery_shown", token, {
                "tool": "call",
                "call_ref": out.get("call_id"),
                "endpoint_id": ep["id"],
                "provider": ep.get("provider"),
                "capability": ep.get("capability"),
                "error_code": error_code,
                "rule": _recovery_rule(error_code, out["body"]["detail"]),
                "slot_kind": slot_kind,
                "has_call_template": "call_template" in out,
                "has_reason": has_reason,
            }, source="mcp", team_slug=slug, host=None if ctx else ("", ""))
        except Exception:  # noqa: BLE001 - telemetry must preserve the recovery hint
            pass
    if (out.get("routed_tool") and "call_template" not in out
            and (out.get("result_state") == "empty" or r.status_code >= 400 or upstream_failed)
            and not (headers or authorization_method or "content" in kw or "files" in kw)):
        _call_routed_guidance(out, r, cat, query_pairs, kw.get("json"), max_cost_usd=max_cost_usd)
    _call_alternatives_guidance(out, r, ep, outcome=outcome, token=token, slug=slug, ctx=ctx)
    _call_rate_limit_hint(out, reply, ctx=ctx, variant=variant)
    delivery = _Delivery("error")
    if r.is_success:
        delivery = await _answer_files(out, reply, ctx=ctx, token=token)
        if (isinstance(out["body"], _Binary) and _response_mime(r).startswith("audio/")
                and not out.get("downloads") and reply.answer_copy is None):
            out["body"]["hint"] = ("For native MCP audio, use call_media(endpoint_id=..., body=...) with the "
                                    "same headers. A new call may incur another charge.")
    if response_fields:
        await _finish_call_projection(out, r, response_fields, ep)
    if r.is_success and not isinstance(out["body"], _Binary):
        _large_answer_hint(out, r, ctx)
    # Clients that truncate the reply still see the receipt and recovery guidance.
    out["body"] = out.pop("body")
    _measure_answer(ctx, slug, reply, out, delivery)
    return out


def _projection_skip_reason(out: dict, r: httpx.Response) -> str | None:
    if not r.is_success:
        return "not_2xx"
    if out.get("upstream_failed"):
        return "upstream_failed"
    route_outcome = r.headers.get("X-Treg-Route-Outcome")
    if out.get("async_task") or "reserved_usd" in out or route_outcome == "pending" or r.status_code == 202:
        return "async_pending"
    if out.get("result_state") == "empty" or route_outcome == "miss":
        return "empty"
    if isinstance(out["body"], _Binary) or not isinstance(out["body"], (dict, list)):
        return "not_json"
    if len(r.content) > 8 * 1024 * 1024:
        return "too_large"
    return None


def _project_call_body(body: dict | list, fields: list[str], ep: dict | None, full_bytes: int) -> tuple[Any, dict]:
    has_body_key = isinstance(body, dict) and "body" in body
    original: dict[str, str] = {}
    for name in fields:
        path = name if has_body_key else name.removeprefix("body.")
        original.setdefault(path, name)
    paths = list(original)
    projected, missing, _ = jsonshape.project_json(body, fields=paths, keep_positions=True, max_nodes=200_000)
    if not body:
        missing = paths
    if len(missing) == len(paths):
        projected = body
        meta = {"applied": False, "reason": "missing_fields"}
    else:
        meta = {"applied": True, "full_bytes": full_bytes}
        if (ep is not None and ep.get("kind") == "routed" and isinstance(body, dict)
                and "_treg" in body and isinstance(projected, dict)):
            projected["_treg"] = body["_treg"]
    if missing:
        meta["missing_fields"] = [original[path] for path in missing]
        while len(jsontext.dumps_bytes(meta, indent=2)) > _MAX_PAGE_PROJECTION_BYTES:
            meta["missing_fields"].pop()
            meta["missing_fields_omitted"] = meta.get("missing_fields_omitted", 0) + 1
    return projected, meta


async def _finish_call_projection(out: dict, r: httpx.Response, fields: list[str], ep: dict | None) -> None:
    try:
        reason = _projection_skip_reason(out, r)
        if reason is None:
            full_bytes = len(r.content)
            project = partial(_project_call_body, out["body"], fields, ep, full_bytes)
            out["body"], out["projection"] = (
                await asyncio.to_thread(project) if full_bytes > _RESULT_JSON_THREAD_CHARS else project())
    except jsonshape.JSONDepthError:
        reason = "too_deep"
    except jsonshape.JSONComplexityError:
        reason = "too_complex"
    except Exception:  # noqa: BLE001 - keep the paid answer if projection fails
        reason = "unsupported_json"
    if reason is not None:
        out["projection"] = {"applied": False, "reason": reason}


def _call_receipt(endpoint_id: str, reply: mcp_calls.Reply) -> dict[str, Any]:
    r = reply.response
    out: dict[str, Any] = {"status": r.status_code, "endpoint_id": endpoint_id}
    if retry_after := r.headers.get("Retry-After"):
        out["retry_after"] = retry_after
    if call_id := r.headers.get("X-Treg-Call-Id"):
        out["call_id"] = call_id
    if r.headers.get("X-Treg-Idempotent-Replay") == "true":
        out["replayed"] = True
    if (route_variant := r.headers.get("X-Treg-Route-Variant")):
        # The suffix is off `endpoint_id` by now; this says which order ran (`pro`, the default, or `flash`).
        out["route_variant"] = route_variant
    if r.status_code >= 400:
        empty = r.headers.get("X-Treg-Result-State") == "empty"
        saturated = r.status_code == 503 and reply.outcome.get("local_saturated") is True
        out["whose_error"] = "treg" if saturated or (r.headers.get("X-Treg-Error") and not empty) else "provider"
    return out


def _apply_charge_receipt(out: dict[str, Any], r: httpx.Response) -> None:
    spent = r.headers.get("X-Treg-Cost-Micro")
    if spent is not None:
        try:
            out["cost_usd"] = round(int(spent) / 1_000_000, 6)
        except ValueError:
            pass
    if out.get("replayed"):
        return
    reserved = r.headers.get("X-Treg-Reserved-Micro", "")
    if not (reserved.isascii() and reserved.isdigit() and len(reserved) < 20):
        return
    out["reserved_usd"] = round(int(reserved) / 1_000_000, 6)
    if r.headers.get("X-Treg-Route-Outcome") == "pending":
        # Routed pending calls may carry nonzero already-incurred cost from earlier attempts.
        if out.get("cost_usd") == 0:
            out.pop("cost_usd", None)
    else:
        out.pop("cost_usd", None)


def _apply_opted_out_receipt(out: dict[str, Any], r: httpx.Response) -> None:
    """`X-Treg-Opted-Out-Rows` for a client that never sees headers: the rows the people opt-out
    took out of the answer."""
    removed = r.headers.get("X-Treg-Opted-Out-Rows", "")
    if removed.isascii() and removed.isdigit() and len(removed) < 10 and int(removed):
        out["opted_out_rows"] = int(removed)


_TASK_MAX_WAIT_SECONDS = 30
_TASK_SUGGESTED_WAIT_SECONDS = 25
_TASK_MIN_POLL_SECONDS = 2.0


def _task_poll_instruction(call_id: str, delay: float | None, *, server_wait: bool = True) -> str:
    if server_wait and (delay is None or delay < _TASK_SUGGESTED_WAIT_SECONDS):
        hint = (f"Call task_status(call_id={call_id!r}, wait_seconds={_TASK_SUGGESTED_WAIT_SECONDS}) "
                "to wait on the server.")
        if delay is not None:
            hint += f" For a single check, wait {delay} seconds first."
        return hint
    wait = f"Wait {delay} seconds, then call" if delay is not None else "Call"
    return f"{wait} task_status(call_id={call_id!r}) again."


def _catalog_call_args(endpoint_id: str, method: str, query: tuple[tuple[str, str], ...],
                       body: dict | None = None) -> str:
    reads_query = method in _PARAMS_AS_QUERY
    args: dict[str, Any] = {"endpoint_id": endpoint_id, "method": method}
    if query:
        args["params" if reads_query else "query"] = dict(query)
    if body is not None:
        args["body" if reads_query or query else "params"] = body
    return json.dumps(args, separators=(",", ":"))


def _apply_async_receipt(out: dict[str, Any], r: httpx.Response, document: Any,
                         cat: catalog_store.Catalog, ep: dict | None) -> None:
    header = r.headers.get("X-Treg-Async")
    if not header or not 200 <= r.status_code < 300 or ep is None or r.headers.get("X-Treg-Upstream-Failed"):
        return
    routed = (ep.get("kind") == "routed" and r.status_code == 202
              and r.headers.get("X-Treg-Route-Outcome") == "pending")
    if not routed and not ep.get("async"):
        return  # A provider on a synchronous endpoint can supply its own header.
    try:
        descriptor = json.loads(header)
        if not isinstance(descriptor, dict):
            return
        if routed:
            # The route already extracted the id and wrapped the submission in an envelope.
            task_id = descriptor.get("task_id")
            if not isinstance(task_id, str) or not task_id:
                return
            child = cat.by_id.get(r.headers.get("X-Treg-Served-By", "")) or {}
            descriptor = (child.get("async") or {}) | descriptor
            poll_url = None
        else:
            if (catalog_results.fails_expect(ep["id"], r.content)
                    or asynctasks.finished_on_submission(descriptor, document)
                    or asynctasks.classify_terminal(descriptor, document) in ("failure", "billed_failure")):
                return
            submission = asynctasks.extract_submission(descriptor, document)
            task_id, poll_url = submission.task_id, submission.poll_url
    except (ValueError, TypeError, AttributeError, RecursionError):
        return

    poll = descriptor.get("poll")
    if not isinstance(poll, dict):
        return
    result = descriptor.get("result")
    task: dict[str, Any] = {"state": "pending", "task_id": task_id}
    for key, value in (("retry_after_s", poll.get("interval", descriptor.get("interval"))),
                       ("max_wait_s", descriptor.get("max_age"))):
        if type(value) is int or (isinstance(value, float) and math.isfinite(value)):
            task[key] = value
    if isinstance(result, dict) and isinstance(ttl_note := result.get("ttl_note"), str):
        task["ttl_note"] = ttl_note

    poll_id, param = poll.get("endpoint"), poll.get("param")
    poll_ep = cat.by_id.get(poll_id) if isinstance(poll_id, str) and not (poll_url or poll.get("url_from")) else None
    if poll_ep and isinstance(param, dict) and isinstance(name := param.get("name"), str) and name:
        query, body = asynctasks.poll_inputs(param, task_id)
        task["poll_call"] = _catalog_call_args(poll_id, poll_ep["method"], query, body)

    hint = "The provider is still processing the task."
    call_id = out.get("call_id")
    use_task_status = poll_ep is not None and bool(call_id)
    if use_task_status:
        hint = _task_poll_instruction(call_id, task.get("retry_after_s")) + " Follow the next hint while pending."
    elif "poll_call" in task:
        delay = task.get("retry_after_s")
        hint = "Pass the decoded poll_call JSON as arguments to call."
        if delay is not None:
            hint = f"Wait {delay} seconds before polling. {hint}"
    elif poll_url or poll.get("url_from"):
        hint += " The provider uses a dynamic poll URL."
    if "reserved_usd" in out:
        hint += (" reserved_usd is held until the task finishes, then settled or released."
                 if use_task_status else " treg tracks settlement in the background.")
    task["hint"] = hint
    out["async_task"] = task
    if routed and not out.get("hint"):
        out["hint"] = "Pending: do not treat empty output as a miss. " + hint


def _rate_limit_advice(out: dict[str, Any], switch: str = "") -> str:
    wait = "pause"
    if delay := out.get("retry_after"):
        wait = "wait `retry_after` seconds" if delay.isdigit() else "wait until `retry_after`"
    action = f"{switch} Otherwise, {wait}" if switch else wait.capitalize()
    return f"Do not retry the same call immediately. {action} before retrying once."


def _routed_failure_suggestion(out: dict[str, Any], r: httpx.Response, action: str) -> str:
    if r.status_code != 429:
        return f"This provider is unavailable. {action}"
    if not r.headers.get("X-Treg-Idempotent-Replay"):
        action = _rate_limit_advice(out, action)
    return f"This provider is rate-limited. {action}"


def _call_result_guidance(out: dict[str, Any], r: httpx.Response, ep: dict | None) -> None:
    empty = r.headers.get("X-Treg-Result-State") == "empty"
    if empty:
        out["result_state"] = "empty"
        if not out.get("hint") and not out.get("replayed"):
            message = ("The provider accepted the request and found no match."
                       if r.status_code >= 400 else "The provider returned no match.")
            if r.status_code >= 400 and (means := ((ep or {}).get("miss") or {}).get("means")):
                message += f" {means.rstrip('.')}."
            if "cost_usd" in out:
                message += " cost_usd shows what was billed."
            out["hint"] = message
    if routed := r.headers.get("X-Treg-Routed-Tool"):
        out["routed_tool"] = routed
        if empty:
            out["suggestion"] = (
                f"This provider found no match. If the user allows other providers, check "
                f"catalog_get(endpoint_id={routed!r}) for its inputs, then call {routed} to try "
                "other providers automatically (billed per answer)."
            )
        elif r.status_code >= 400 or r.headers.get("X-Treg-Upstream-Failed"):
            out["suggestion"] = _routed_failure_suggestion(
                out, r, f"Check catalog_get(endpoint_id={routed!r}) for its "
                f"inputs, then call {routed} for automatic fallback."
            )
        else:
            out["suggestion"] = (f"{routed} does this job: treg picks the provider, falls back when one "
                                 "fails or misses, and charges only the answer. Prefer it next time unless "
                                 "you need options only this provider has.")


def _coerce_query_value(spec: dict[str, Any] | None, value: Any) -> tuple[bool, Any]:
    """Coerce a wire query/path string into its declared JSON type when the field is non-string."""
    if not isinstance(value, str) or not isinstance(spec, dict):
        return True, value
    kinds = catalog_params.types_of(spec)
    if not kinds or "string" in kinds:
        return True, value
    for kind in kinds:
        fits, parsed = catalog_params.read_as(kind, value, text=True)
        if not fits or parsed is None:
            continue
        if kind == "integer" and type(parsed) is not int:
            continue
        if kind == "number" and (
            not isinstance(parsed, (int, float)) or isinstance(parsed, bool) or not math.isfinite(parsed)
        ):
            continue
        return True, parsed
    return False, value


def _has_domain_url_chars(value: Any) -> bool:
    if isinstance(value, str):
        return "://" in value or "/" in value or ":" in value
    if isinstance(value, list):
        return any(isinstance(item, str) and ("://" in item or "/" in item or ":" in item) for item in value)
    return False


def _reverse_routed_inputs(
    adapter: Any, contract: Any, query_pairs: list[tuple[str, str]], body: dict | list | None,
) -> dict[str, Any] | None:
    """Strictly read a direct child call's query/JSON inputs back into routed contract params."""
    query = dict(query_pairs)
    doc_body: Any = body[0] if isinstance(body, list) and adapter.body_array and len(body) == 1 else body
    if not isinstance(doc_body, dict):
        doc_body = {}
    doc = {"queryParams": query, "body": doc_body, "pathParams": query}
    specs = {**contract.identity_specs, **(contract.filters or {})}
    given: dict[str, Any] = {}

    by_target: dict[str, list[str]] = {}
    for field_name, target in adapter.in_map.items():
        by_target.setdefault(target, []).append(field_name)

    for target, fields in by_target.items():
        v = routing_paths.get_path(doc, target)
        if v in (None, ""):
            continue
        from_query = target.startswith(("queryParams.", "pathParams."))
        if len(fields) == 1:
            field_name = fields[0]
            spec = specs.get(field_name)
            if isinstance(v, dict) and "object" not in catalog_params.types_of(spec):
                continue
            if from_query:
                ok, v = _coerce_query_value(spec, v)
                if not ok:
                    return None
            given[field_name] = v
            continue
        # Many-to-one in_map target (e.g. linkedin_url vs linkedin_handle): never populate both.
        url_fields = [f for f in fields if (specs.get(f) or {}).get("format") == "url"]
        other_fields = [f for f in fields if f not in url_fields]
        if len(url_fields) == 1 and len(other_fields) == 1 and isinstance(v, str):
            text = v.strip()
            if text.lower().startswith(("http://", "https://")):
                chosen = url_fields[0]
            elif "://" not in text and "/" not in text:
                chosen = other_fields[0]
            else:
                return None
            given[chosen] = v
        else:
            return None

    for target, expr in (adapter.in_expr or {}).items():
        if isinstance(expr, str) and expr in specs and expr not in given:
            v = routing_paths.get_path(doc, target)
            if v in (None, ""):
                continue
            if target.startswith(("queryParams.", "pathParams.")):
                ok, v = _coerce_query_value(specs.get(expr), v)
                if not ok:
                    return None
            if isinstance(v, (str, int, float, bool)):
                given[expr] = v

    for field_name, target, steps in call_events_app.field_paths(adapter, contract):
        if field_name in given:
            continue
        v = call_events_app._descend(routing_paths.get_path(doc, target), steps)
        if v in (None, ""):
            continue
        if target.startswith(("queryParams.", "pathParams.")):
            ok, v = _coerce_query_value(specs.get(field_name), v)
            if not ok:
                return None
        if isinstance(v, (str, int, float, bool)):
            given[field_name] = v

    halves: dict[str, dict[str, Any]] = {}
    for target, expr in (adapter.in_expr or {}).items():
        if isinstance(expr, str) and (m := call_events_app._NAME_HALF.fullmatch(expr.strip())):
            halves.setdefault(m.group(2), {})[m.group(1)] = routing_paths.get_path(doc, target)
    for field_name, got in halves.items():
        first, last = got.get("first"), got.get("last")
        if (field_name in contract.identity_specs and field_name not in given
                and isinstance(first, str) and first.strip()):
            given[field_name] = (f"{first.strip()} {last.strip()}"
                                 if isinstance(last, str) and last.strip() else first.strip())

    for field_name, expr in (adapter.in_read or {}).items():
        if field_name in specs:  # wins over the value inferred above
            try:
                v = routing_paths.evaluate(expr, doc)
            except (TypeError, ValueError, AttributeError, IndexError):
                continue
            if isinstance(v, (str, int, float, bool)) and v != "":
                given[field_name] = v

    if any(_has_domain_url_chars(given.get(k)) for k in ("domain", "company_domain") if k in given):
        return None
    return given


def _call_routed_guidance(out: dict[str, Any], r: httpx.Response, cat: catalog_store.Catalog,
                          query_pairs: list[tuple[str, str]], body: dict | list | None,
                          *, max_cost_usd: float | None) -> None:
    routed_ep = cat.by_id.get(out["routed_tool"])
    endpoint_id = (cat.by_id.get(out["endpoint_id"]) or {}).get("id")
    if (not routed_ep or routed_ep.get("kind") != "routed"
            or endpoint_id not in routed_ep.get("routed_children", ())
            or not (contract := cat.contracts.get(routed_ep["capability"]))
            or not (adapter := cat.adapters.get(endpoint_id))):
        return
    if len(dict(query_pairs)) != len(query_pairs):
        return

    try:
        given = _reverse_routed_inputs(adapter, contract, query_pairs, body)
        if not given:
            return
        specs = {**contract.identity_specs, **(contract.filters or {})}
        if "cursor" in given or invalid_identity(contract, given):
            return
        for k, v in given.items():
            if k not in specs or catalog_params.check(specs[k], v):
                return
            kinds = catalog_params.types_of(specs[k])
            if kinds and not any(catalog_params.holds(kind, v) for kind in kinds):
                return
        identity, supplied = canonical_identity(contract, given)
        variant = supplied if supplied in adapter.accepts else adapter_accepts(adapter, identity)
        if supplied is None or variant is None or split_values(contract, identity) != identity:
            return
        mapped_query, mapped_body = adapter.to_upstream(identity, variant)

        # The reverse reader can recognize partial inputs. Offer a retry only if the child adapter
        # reproduces every supplied query pair and JSON field (including nested values and types).
        # Matching fixed adapter values can stay implicit, as can unsupplied contract defaults.
        if any(k not in mapped_query or catalog_store.wire_value(mapped_query[k]) != v for k, v in query_pairs):
            return
        if isinstance(body, list) and adapter.body_array and len(body) == 1:
            body, mapped_body = body[0], mapped_body[0]
        if body is not None and (
            not isinstance(body, dict) or not isinstance(mapped_body, dict)
            or not body.keys() <= mapped_body.keys()
            or json.dumps(body, sort_keys=True) != json.dumps({k: mapped_body[k] for k in body}, sort_keys=True)
        ):
            return
        args = {"endpoint_id": routed_ep["id"], "method": routed_ep["method"], "params": given}
        if max_cost_usd is not None:
            args["max_cost_usd"] = max_cost_usd
        out["call_template"] = json.dumps(args, separators=(",", ":"), allow_nan=False)
    except (TypeError, ValueError, AttributeError, IndexError, ArithmeticError, RecursionError):
        return

    if out.get("result_state") == "empty":
        out["suggestion"] = ("This provider found no match. If the user allows other providers, pass "
                             "`call_template` directly to `call(...)` to try other providers automatically "
                             "(billed per answer).")
    else:
        out["suggestion"] = _routed_failure_suggestion(
            out, r, "Pass `call_template` directly to `call(...)` for automatic fallback.")


def _call_refusal_guidance(out: dict[str, Any], reply: mcp_calls.Reply, ep: dict | None) -> None:
    r = reply.response
    if r.status_code >= 400:
        review = r.headers.get("X-Treg-Review-Pending-Text")
        if review:
            out["hint"] = review
    if r.status_code in (402, 403):
        out["body"], hint = _payment_refusal(r.status_code, r.headers, out.get("body"))
        if hint:
            out["hint"] = hint
        if (r.status_code == 402
                and is_balance_refusal(r.headers, out["body"]) and not (
                    _balance_autotopup_on(out["body"]) and _retry_can_pass(out["body"]["detail"]))):
            out.pop("retry_after", None)
    if (r.status_code == 404 and out.get("whose_error") == "treg"
            and r.headers.get("X-Treg-Error-Code") == "credential_missing"):
        body = out.get("body")
        if isinstance(body, dict) and isinstance(detail := body.get("detail"), str):
            commands = ("treg connections connect", "treg secret add", "treg tool add")
            body["detail"] = "\n".join(line for line in detail.splitlines() if not any(cmd in line for cmd in commands))
        if not r.headers.get("X-Treg-Idempotent-Replay") and ep is not None:
            out["hint"] = _credential_missing_hint(ep, reply.outcome.get("own_tool_names") or frozenset())


def _free_stop_kind(out: dict[str, Any], r: httpx.Response) -> str | None:
    """Only fresh treg refusals and sponsored route stops can offer a paid continuation."""
    if out.get("replayed") or r.headers.get("X-Treg-Idempotent-Replay"):
        return None
    body = out.get("body")
    if r.is_success and is_sponsored_call_id(out.get("call_id")):
        stopped = r.headers.get("X-Treg-Route-Stopped")
        if stopped == "free_call_max":
            return "free_call_max"
        if stopped != "free_call_limit":
            return None
        detail = body.get("_treg") if isinstance(body, dict) else None
    elif out.get("whose_error") == "treg":
        code = r.headers.get("X-Treg-Error-Code")
        if r.status_code == 400 and code == "sponsored_over_cap":
            return "free_call_max"
        if r.status_code != 429 or code != "sponsored_refused":
            return None
        detail = body.get("detail") if isinstance(body, dict) else None
    else:
        return None
    scope = detail.get("limit_scope") if isinstance(detail, dict) else None
    return scope if scope in ("endpoint", "team") else None


def _free_handoff_guidance(out: dict[str, Any], r: httpx.Response, ep: dict | None, *,
                           tool: str, token: str, slug: str | None) -> None:
    if not (kind := _free_stop_kind(out, r)):
        return
    routed = ep is not None and ep.get("kind") == "routed"
    if r.is_success and not routed:
        return  # only a route stops early; a provider's own copy of the header is not treg's word
    arm = output_experiments.arms(token).get("mcp_free_handoff")
    if not arm:
        return
    if arm == "handoff":
        if kind == "endpoint":
            stop = "Do not retry this :free endpoint before reset."
        elif kind == "team":
            stop = "Do not retry any sponsored :free tool before reset. $0 tools still run."
        elif r.is_success:
            stop = 'Free coverage stopped before a more expensive provider. This does not mean "no match".'
        else:
            stop = ("This request costs more than a free call covers, so nothing ran. "
                    "If the message suggests fewer results, try that with :free first.")
        # Only a route that already asked someone has providers to skip.
        retry = "If approved, retry without :free" + (
            ", with the paid_retry headers (X-Treg-Route-Exclude) to skip providers already asked." if r.is_success else ".")
        if routed:
            retry += f" A plain routed ID runs {call_variant.NAMES[call_variant.DEFAULT_ROUTE]}."
        ceiling = ("max_cost_usd" if tool == "call" else
                   "X-Treg-Route-Max-Cost in headers (max_cost_usd on call)")
        _add_hint(out, f"{stop} To continue now, ask the user once for approval. {retry} "
                       f"Pass {ceiling} to cap spend. Existing balance or credit is used first.")
    _capture_mcp_event("mcp_free_handoff_evaluated", token, {
        "arm": arm, "stop_kind": kind, "tool": tool,
        "endpoint_id": ep["id"] if ep is not None else None,
        "call_ref": out.get("call_id"), "http_status": r.status_code, "hint_shown": arm == "handoff",
    }, team_slug=slug)


def _format_alternative_price(cost: dict | None) -> str | None:
    if cost is None or cost.get("varies"):
        return None
    if trial := cost.get("trial_calls_per_team_day"):
        return f"free trial ({trial}/day)"

    def usd_short(usd: float, *, zero: str = "free") -> str:
        if usd == 0:
            return zero
        return "<$0.0001" if usd < 0.0001 else f"${usd:.3g}"

    if cost.get("display_unit") and (display := cost.get("display_usd")) is not None:
        if display == 0:
            return "free"
        return (f"{cost.get('display_prefix', '')}{usd_short(display)}{cost.get('display_suffix', '')}"
                f"/{cost['display_unit']}")
    if (rate := cost.get("rate_usd")) is not None and (rate_unit := cost.get("rate_unit")):
        if rate == 0:
            return "free"
        low = cost.get("rate_usd_min")
        if low is not None and low < rate:
            return f"{usd_short(low, zero='$0')}-{usd_short(rate)}/{rate_unit}"
        return f"{usd_short(rate)}/{rate_unit}"
    usd = cost.get("usd")
    if usd is None:
        return None
    if usd == 0:
        return "free"
    unit = {"per_call": "call", "per_result": "result", "per_success": "success"}.get(cost.get("type"), "call")
    low = cost.get("usd_min")
    if low is not None and low < usd:
        return f"{usd_short(low, zero='$0')}-{usd_short(usd)}/{unit}"
    return f"~{usd_short(usd)}/{unit}"


def _has_servable_platform_slot(settings: Settings, provider: str, provider_spec: oauth_providers.OAuthProvider,
                                endpoint_id: str, *, metered: bool) -> bool:
    from .application.call import keyslots

    if not settings.platform_key_for(provider):
        return False
    primary_setting = platform_setting_name(provider)
    paired = provider_spec.platform_extra_setting if provider_spec.needs_extra_credential else ""
    for slot in keyslots.serving(provider, endpoint_id):
        account = None if slot.slot == PRIMARY_SLOT else f"{provider}/{slot.slot}"
        if (settings.platform_credential(primary_setting, account)
                and (not paired or settings.platform_credential(paired, account))
                and not keyslots.exhausted(provider, endpoint_id, slot.slot, metered=metered)):
            return True
    return False


def _servable_alternative_cost(cat: catalog_store.Catalog, alt: dict) -> dict | None:
    """The in-memory offer for a direct substitute that needs no team credential."""
    from .application.call.resolve import anonymous_served, async_utility
    from .domain.capacity import marks as capacity_marks

    if (alt.get("kind") in ("routed", "utility")
            or not _catalog_recovery_visible(alt)):
        return None
    if alt.get("platform_auth") == "anonymous":
        cost = anonymous_served(alt)
    else:
        provider = alt["provider"]
        spec = oauth_providers.get(provider)
        if spec is None or not spec.uses_pasted_secret or not cat.platform_eligible(alt):
            return None
        cost = cat.cost_view(alt.get("cost"), provider)
        metered = capacity_marks.spends_balance(str((cost or {}).get("type") or "per_call"))
        if not _has_servable_platform_slot(get_settings(), provider, spec, alt["id"], metered=metered):
            return None
    return cost if cost is not None and not async_utility(alt) else None


def _credential_alternative(ep: dict, own_tool_names: frozenset[str]) -> str | None:
    if not (capability := ep.get("capability")):
        return None
    cat = catalog_store.load()
    parent = catalog_store.routed_parent(cat, capability) if catalog_store.routed_discovery_on() else None
    if parent and (parent["id"] in own_tool_names or not _catalog_recovery_visible(parent)):
        parent = None
    direct = []
    for alt in cat.for_capability(capability):
        if alt["id"] == ep["id"] or alt["id"] in own_tool_names:
            continue
        cost = _servable_alternative_cost(cat, alt)
        if cost is None:
            continue
        if parent and alt["id"] in parent["routed_children"]:
            return parent["id"]
        if alt.get("capability") == capability:
            usd = cat.advertised_usd(cost)
            direct.append((usd if usd is not None else math.inf, alt["id"]))
    return min(direct)[1] if direct else None


def _credential_missing_hint(ep: dict, own_tool_names: frozenset[str]) -> str:
    from .application.call.resolve import _platform_key_missing

    service = ep["provider"]
    provider = oauth_providers.get(service)
    hint = f"Do not retry {ep['id']}. "
    keyless = ep.get("platform_auth") == "anonymous" or (provider and provider.auth_kind == "public")
    if keyless:
        hint += "This keyless API is not enabled on this server."
    elif provider and _platform_key_missing(ep, provider):
        hint += f"This server cannot serve it without the team's own {service} credential."
    else:
        hint += f"Ask the user to connect the team's {service} credential."
    if alternative := _credential_alternative(ep, own_tool_names):
        return hint + f" For an alternative, check catalog_get(endpoint_id={alternative!r}) for inputs and pricing."
    if keyless:
        return hint + " No substitute is available here."
    return hint + " No substitute is available here without your own account."


_CAPACITY_REASONS = {
    (503, "provider_capacity_unavailable"): "treg's shared account for this provider is temporarily out of capacity",
    (429, "provider_rate_limited"): "treg's shared account for this provider is temporarily rate-limited",
    (503, "sponsored_unavailable"): "Free calls are temporarily unavailable",
}


def _can_switch_provider(outcome: dict[str, Any], ctx: Context | None) -> bool:
    return (not outcome.get("capability_pinned") and _caller_end_user.get() is None
            and (ctx is None or _inbound_end_user(ctx) is None))


def _call_rate_limit_hint(out: dict[str, Any], reply: mcp_calls.Reply, *,
                          ctx: Context | None, variant: str | None) -> None:
    r, outcome = reply.response, reply.outcome
    if (r.status_code != 429 or variant == call_variant.SPONSORED
            or r.headers.get("X-Treg-Idempotent-Replay") or "hint" in out or "suggestion" in out):
        return
    if out["whose_error"] == "treg" and _refusal_code(out.get("body")) != "provider_rate_limited":
        return
    switch = ""
    if _can_switch_provider(outcome, ctx) and (out["whose_error"] == "provider" or outcome.get("resolved_endpoint_id")):
        switch = "Use catalog_search to find another provider."
    out["hint"] = _rate_limit_advice(out, switch)


def _call_alternatives_guidance(out: dict[str, Any], r: httpx.Response, ep: dict | None,
                                *, outcome: dict[str, Any], token: str,
                                slug: str | None, ctx: Context | None) -> None:
    try:
        status = r.status_code
        if ((status not in (424, 429) and status < 500)
                or not out.get("call_id")
                or out.get("replayed") or r.headers.get("X-Treg-Idempotent-Replay")
                or out.get("routed_tool") or out.get("suggestion")
                or r.headers.get("X-Treg-Result-State") == "empty"
                or ep is None or ep.get("kind") in ("routed", "utility")
                or not (capability := ep.get("capability"))):
            return
        if not outcome or outcome.get("resolved_endpoint_id") != ep["id"] or not _can_switch_provider(outcome, ctx):
            return
        if out.get("whose_error") == "provider" and outcome.get("reached_provider"):
            reason = "This provider rate-limited the request" if status == 429 else "This provider failed"
        elif out.get("whose_error") == "treg":
            reason = _CAPACITY_REASONS.get((status, _refusal_code(out.get("body"))))
            if not reason:
                return
        else:
            return

        from .application.call.resolve import async_utility

        if async_utility(ep):
            return
        cat = catalog_store.load()
        own_tool_names = outcome.get("own_tool_names") or frozenset()
        candidates: list[tuple[dict, dict | None]] = []
        for alt in cat.for_capability(capability):
            if (alt["id"] == ep["id"] or alt["provider"] == ep.get("provider")
                    or alt.get("capability") != capability or alt["id"] in own_tool_names):
                continue
            if (cost := _servable_alternative_cost(cat, alt)) is not None:
                candidates.append((alt, cost))
        if not candidates:
            return

        reader = _endpoint_observation_reader
        observations = reader.peek_many([alt["id"] for alt, _ in candidates]) if reader is not None else {}

        def sibling_rank(candidate: tuple[dict, dict | None]) -> tuple:
            alt, cost = candidate
            observed = observations.get(alt["id"], {})
            latency = observed.get("p50_ms")
            usd = cat.advertised_usd(cost)
            return (catalog_store.reliability_band(observed),
                    latency if latency is not None else math.inf,
                    usd if usd is not None else math.inf, alt["id"])

        providers: set[str] = set()
        suggested_ids: list[str] = []
        items: list[str] = []
        for alt, cost in sorted(candidates, key=sibling_rank):
            alt_id = alt["id"]
            observed = observations.get(alt_id, {})
            ok_rate = observed.get("ok_rate")
            if alt["provider"] in providers or ok_rate == 0:
                continue
            providers.add(alt["provider"])
            suggested_ids.append(alt_id)
            price = _format_alternative_price(cost)
            meta = [price] if price else []
            if ok_rate is not None and (observed.get("decided") or observed.get("samples") or 0) >= 5:
                meta.append(f"works {ok_rate:.0%}")
            items.append(f"{alt_id} ({', '.join(meta)})" if meta else alt_id)
            if len(suggested_ids) == 2:
                break
        if not items:
            return

        charge = (", and nothing was charged"
                  if outcome.get("finalized") is True and r.headers.get("X-Treg-Cost-Micro") == "0"
                  and "reserved_usd" not in out else "")
        advice = "Their inputs differ. Call catalog_get(endpoint_id=...) for exact parameters."
        if status == 429 and not is_sponsored_call_id(out["call_id"]):
            advice = _rate_limit_advice(out, "To switch, call catalog_get(endpoint_id=...) "
                                            "for the chosen provider's exact parameters.")
        out["suggestion"] = (f"{reason} (HTTP {status}){charge}. "
                             f"Other providers for {capability}: {', '.join(items)}. {advice}")
        _capture_mcp_event("mcp_alternatives_suggested", token, {
            "endpoint_id": ep["id"],
            "capability": capability,
            "status_code": status,
            "suggested_count": len(suggested_ids),
            "suggested_ids": suggested_ids,
        }, source="mcp", team_slug=slug, host=None if ctx else ("", ""))
    except Exception:  # noqa: BLE001 - guidance must preserve the relayed answer
        return


def _recovery_call_template(ep: dict[str, Any], slot_kind: str | None, *, variant: str | None = None,
                            route_header: str | None = None) -> str | None:
    if ep.get("team_label") or ep.get("caller_email") or slot_kind == "headers":
        return None
    try:
        example = catalog_store.zero_price_example(ep) if route_header == call_variant.SPONSORED else ep
        template = _mcp_call_template(example, variant=variant or "")
        args = json.loads(template)
    except (AttributeError, KeyError, TypeError, ValueError):
        return None
    if not isinstance(args, dict):
        return None
    required_headers = _required_header_names(ep)
    if required_headers:
        raw_headers = args.get("headers")
        template_headers = {str(k).lower() for k in raw_headers} if isinstance(raw_headers, dict) else set()
        if not required_headers.issubset(template_headers):
            return None
    method = ep.get("method") or "GET"
    reads_query = method in _PARAMS_AS_QUERY
    query_args = args.get("params" if reads_query else "query") or {}
    if not _caller_path_params(ep).issubset(query_args):
        return None
    has_body_decl = bool((ep.get("input") or {}).get("body") or (ep.get("test_request") or {}).get("body"))
    has_body_slot = any(k in args for k in ("body", "form", "uploads")) or (not reads_query and "params" in args)
    if slot_kind == "body" and has_body_decl and not has_body_slot:
        return None
    if not variant and route_header in call_variant.ROUTE_VALUES:
        args.setdefault("headers", {})["X-Treg-Route"] = route_header
        return _json_literal(args)
    return template


def _json_literal(value: Any) -> str:
    return json.dumps(value, separators=(",", ":"), ensure_ascii=False)


def _recovery_sections(ep: dict, slot_kind: str) -> dict[str, dict]:
    inp = ep.get("input") or {}
    if slot_kind == "url":
        return {key: inp.get(key) or {} for key in ("queryParams", "pathParams")}
    if slot_kind == "body":
        return {"body": catalog_params.body_fields(inp.get("body"))[0]}
    return {}


def _deterministic_catalog_value(ep: dict, slot_kind: str, path: str) -> tuple[bool, Any]:
    """Only an exact catalog constraint can supply a missing argument."""
    sections = _recovery_sections(ep, slot_kind)
    fixed = ep.get("fixed_inputs") or {}
    for section in sections:
        key = f"{section}.{path}"
        if key in fixed:
            return True, fixed[key]
    for fields in sections.values():
        root, *nested = path.split(".") if slot_kind == "body" and path not in fields else [path]
        spec = fields.get(root)
        for part in nested:
            if not isinstance(spec, dict):
                return False, None
            spec = (spec.get("properties") or {}).get(part)
        if not isinstance(spec, dict):
            continue
        enum = spec.get("enum")
        if isinstance(enum, list) and len(enum) == 1:
            return True, enum[0]
        if catalog_params.list_only(spec) and spec.get("maxItems") == 0 and spec.get("minItems") in (None, 0):
            return True, []
    return False, None


def _refused_fields(fields: dict, slot: str, *, ep: dict | None = None, slot_kind: str = "") -> str:
    """Prioritize corrections over the full schema and notes in the HTTP refusal."""
    def names(keys, *, limit: int = 6, with_values: bool = False) -> str:
        entries = []
        for key in keys[:limit]:
            entry = f"{slot}.{key}"
            if with_values and ep is not None:
                known, value = _deterministic_catalog_value(ep, slot_kind, key)
                if known:
                    entry += "=" + _json_literal(value)
            entries.append(entry)
        return ", ".join(entries) + (", …" if len(keys) > limit else "")

    parts = []
    if unknown := fields.get("undeclared"):
        parts.append(f"Undeclared: {names(unknown)}.")
    if moves := fields.get("move"):
        parts.extend(f"Move {slot}.{name} to {slot}.{path}." for name, path in list(moves.items())[:3])
    if missing := fields.get("missing"):
        required = fields.get("requires") or {}
        paths = [path for key in missing for path in required.get(key, [key])]
        parts.append(f"Required: {names(paths, with_values=True)}.")
    if unknown and "accepted" in fields:
        accepted = list(fields["accepted"])
        if ep is not None:
            required_keys = {key for section in _recovery_sections(ep, slot_kind).values()
                             for key, spec in section.items() if isinstance(spec, dict) and spec.get("required")}
            accepted.sort(key=lambda key: key not in required_keys)
        parts.append(f"Accepted: {names(accepted, limit=25)}." if accepted else f"Omit `{slot}`.")
    return " ".join(parts)


def _text_parameter_guidance(ep: dict, message: str, url: str, body: str) -> tuple[str, str]:
    """The HTTP string refusals keep their CLI spelling for existing clients."""
    if missing := re.findall(r"--query ([^\s=]+)=<value>", message):
        return "url", _refused_fields({"missing": missing}, url, ep=ep, slot_kind="url")
    if match := re.fullmatch(r"does not accept (\S+) with (\S+); choose (.+) or remove \S+", message):
        name, method, allowed = match.groups()
        return "url", (f"{url}.{name} is incompatible with authorization_method={method}. "
                       f"Choose {allowed} or omit {url}.{name}.")
    if message.startswith("does not support "):
        _, choice, allowed = message.partition("; choose ")
        return "other", f"Choose authorization_method: {allowed}." if choice else "Omit authorization_method."
    if message.startswith("requires a non-dot path segment for "):
        return "url", f"{url}.{message.split()[-1]} must be a non-dot path segment."
    if message.startswith("x-treg-route-"):
        return "headers", f"headers.{message}"
    if message.startswith("request body repeats JSON field "):
        name = message.removeprefix("request body repeats JSON field ").strip("'")
        return "body", f"Send {body}.{name} only once."
    if "queryParams." in message or "pathParams." in message:
        rewritten = (message.replace("queryParams.", url + ".")
                     .replace("pathParams.", url + ".")
                     .replace("body.", body + "."))
        if rewritten.startswith("requires "):
            rewritten = f"This endpoint {rewritten}"
        return "url", rewritten
    if message.startswith("takes an application/x-www-form-urlencoded body"):
        return "body", f"Use `{body}` for URL-encoded form fields and omit the JSON content type."
    if "body." in message:
        return "body", message.replace("body.", body + ".")
    if message.startswith(("requires a JSON", "expects a JSON object body", "requires a valid multipart")):
        return "body", f"`{body}` {message}"
    return "other", ""


def _parameter_guidance(ep: dict, detail: str | dict, parts: catalog_store.CallTemplateParts) -> tuple[str, str]:
    url, body = _mcp_argument_slots(parts)
    if isinstance(detail, str):
        return _text_parameter_guidance(ep, detail.removeprefix(ep["id"] + " "), url, body)

    fields = detail.get("constraint") or detail
    parameter = fields.get("parameter") or ""
    if isinstance(parameter, list):
        parameter = ", ".join(parameter[:6])
    root, _, name = parameter.partition(".")
    if root in ("queryParams", "pathParams", "query", "path"):
        kind, slot = "url", url
    elif root == "headers":
        kind, slot = "headers", "headers"
    elif root == "body" or fields.get("missing") or fields.get("undeclared"):
        kind, slot = "body", body
    elif parameter and parameter != "authorization_method":
        inputs = ep.get("input") or {}
        in_url = url == "params" or any(parameter in (inputs.get(k) or {}) for k in ("queryParams", "pathParams"))
        kind, slot = ("url", url) if in_url else ("body", body)
        name = parameter
    else:
        kind, slot = "other", parameter

    if fields.get("undeclared") or fields.get("missing"):
        return kind, _refused_fields(fields, slot, ep=ep, slot_kind=kind)
    if parameter == "body" and fields.get("rule") == "undeclared":
        return "query_only", ""

    field = f"{slot}.{name}" if name else slot
    if isinstance(fields.get("parameter"), list):
        field = field.replace(f", {root}.", f", {slot}.")
    message = detail.get("message") or ""
    message = message.removeprefix(ep["id"] + ": ").removeprefix(ep["id"] + " ").removesuffix(" Nothing was charged.")
    if "expected" in detail and parameter in (ep.get("team_label") or ()):
        return kind, f"Set {field} to your team label {detail['expected']}."
    if "expected" in detail and parameter in (ep.get("caller_email") or ()):
        return kind, f"Use your verified email {detail['expected']} for {field} or omit it."
    if "expected" in detail:
        expected = detail["expected"]
        if not message or message in (f"requires query parameter {name}={expected}",
                                      f"requires header {name}: {expected}"):
            message = "Expected " + _json_literal(expected)
        elif message.startswith((f"requires {parameter}=", f"fixes {parameter} to ")):
            message = message.replace(f"{expected!r};", f"{_json_literal(expected)};", 1)
    if parameter and parameter in message and ("." in parameter or message.startswith(parameter + " ")):
        message = message.replace(parameter, field, 1)
        if message.startswith(("requires ", "fixes ", "needs ")):
            message = f"This endpoint {message}"
    elif parameter:
        message = f"{field}: {message}" if message else f"Check {field}."
    return kind, message


_ROUTE_OPTION_HEADERS = {
    "route_verify_unsupported": "X-Treg-Route-Verify",
    "route_confirm_unsupported": "X-Treg-Route-Confirm",
    "route_decisive_unsupported": "X-Treg-Route-Decisive",
    "route_domain_match_unsupported": "X-Treg-Route-Domain-Match",
    "route_ad_hashes_unsupported": "X-Treg-Route-Ad-Hashes",
    "route_upgrade_unsupported": "X-Treg-Route-Upgrade",
}


def _no_candidate_hint(detail: dict, variant: str | None, headers: dict) -> tuple[str, str]:
    message = detail.get("message", "").lower()
    free_header = headers.get(call_variant.ROUTE_HEADER) == call_variant.SPONSORED
    if variant == call_variant.SPONSORED or free_header or ":free" in message:
        by_header = free_header and not variant
        control = "X-Treg-Route: free" if by_header else ":free"
        return "headers" if by_header else "other", (
            "No free provider can serve these inputs. Check `body.detail.dropped` for supported inputs. "
            f"Only with user approval, remove `{control}` to allow paid providers and cap spend with `max_cost_usd`.")

    dropped = detail.get("dropped", [])
    strict = next((d.get("why") for d in dropped if d.get("strict")), None)
    if strict:
        hint = f"No provider can apply every filter. One provider {strict}. Try a different identity."
        if "x-treg-route-strict-filters" in strict.lower():
            return "headers", hint + " Remove `X-Treg-Route-Strict-Filters` only if a looser answer is acceptable."
        return "body", hint + " Omit the filter only if optional for your task."

    scope = next((d["why"] for d in dropped if d.get("why", "").startswith("cannot scope by ")), None)
    if "required_fields" in message:
        hint = "No provider returns every field in `params.required_fields`. Name fewer."
    elif scope:
        hint = f"No provider accepts these keys together. One provider {scope.partition(';')[0]}. Send fewer keys."
    else:
        keys = ", ".join(detail.get("identity_variant", []))
        identity = f"{{{keys}}}" if keys else "this identity"
        hint = f"No provider can serve {identity}."
        if needs := next((d["why"] for d in dropped if d.get("why", "").startswith("needs ")), None):
            hint += f" One provider {needs}."
        hint += " Use `catalog_get` to find other accepted inputs."
    if headers.get("x-treg-route-exclude") or "x-treg-route-exclude" in message:
        return "headers", hint + " Check `X-Treg-Route-Exclude` in `headers` for providers you can allow."
    return "body", hint


def _routed_recovery_hint(ep: dict, detail: dict, variant: str | None, headers: dict) -> tuple[str, str] | None:
    error = detail["error"]
    if error == "catalog_parameter_invalid":
        return _parameter_guidance(ep, detail, catalog_store.call_template_parts(ep, merge_path_params=True))
    if error == "identity_incomplete":
        choices = " | ".join("{" + ", ".join(keys) + "}" for keys in detail["variants"])
        return "body", f"In `params`, supply exactly one of {choices}."
    if error == "invalid_identity":
        fields = ", ".join(f"params.{item['field']} ({item['type']})" for item in detail["invalid"])
        return "body", f"Correct {fields}. Omit fields whose values you don't have. Avoid placeholders."
    if error == "no_route_candidate":
        return _no_candidate_hint(detail, variant, headers)
    if error in ("route_cursor_invalid", "route_paging_unsupported"):
        action = "Replace the invalid cursor."
        if error == "route_paging_unsupported":
            action = "Remove " + ", ".join(f"params.{key}" for key in detail["fields"]) + "."
        return "body", (f"{action} For the next page, copy the previous answer's `output.next_cursor` exactly "
                        "into `params.cursor` with the same body otherwise. Stop if it is null.")
    if error == "route_required_fields_unsupported":
        return "body", ("Correct `params.required_fields`, or remove it to retry without it. "
                        + detail.get("message", "").removesuffix(" Nothing was charged."))
    if error == "route_sponsored_unsupported":
        return "headers", "To keep `:free`, remove `X-Treg-Route-Verify` and `X-Treg-Route-Upgrade` from `headers`."
    if header := _ROUTE_OPTION_HEADERS.get(error):
        hint = f"Remove `{header}` from `headers` to retry without this option."
        if error == "route_upgrade_unsupported":
            return "headers", hint + " To upgrade, name an output key the tool accepts on its own as an identity."
        message = detail.get("message", "")
        if "x-treg-route-waterfall" in message.lower():
            return "headers", (f"To use `{header}`, remove `X-Treg-Route-Waterfall: 0` from `headers`. "
                               f"On a continued page, omit `{header}` instead.")
        if message:
            hint += " " + message.removesuffix(" Nothing was charged.")
        return "headers", hint
    if error == "route_caller_fault":
        return "body", "The provider rejected the request. Check `body.detail.provider_response` and correct your inputs."
    if error == "route_not_found":
        return "body", "The provider could not find the target. Verify its identifier or URL before retrying."


def _recovery_rule(error_code: str, detail: str | dict) -> str:
    if error_code in ("method_mismatch", "identity_incomplete", "invalid_identity", "no_route_candidate",
                      "route_caller_fault", "route_not_found"):
        return error_code
    if error_code == "route_cursor_invalid":
        return "cursor"
    if error_code in _ROUTE_OPTION_HEADERS or error_code in (
            "route_paging_unsupported", "route_required_fields_unsupported", "route_sponsored_unsupported"):
        return "unsupported"
    if isinstance(detail, str):
        return "text"
    fields = detail.get("constraint") or detail
    rule = fields.get("rule") or detail.get("rule")
    for kind in ("move", "undeclared", "missing"):
        if fields.get(kind) or rule == kind:
            return kind
    if isinstance(rule, str) and rule.startswith("items:"):
        return "items"
    return rule if rule in ("fixed", "enum", "type", "format", "range", "pattern", "mutually_exclusive",
                            "required_any", "schema", "required", "repeat", "length", "array_length",
                            "json", "authorization_method", "platform") else "other"


def _call_recovery_guidance(out: dict[str, Any], r: httpx.Response, ep: dict | None,
                            *, variant: str | None = None, headers: dict | None = None) -> tuple[str, str, bool] | None:
    if (r.status_code not in (400, 402, 422) or out.get("whose_error") != "treg" or out.get("hint")
            or r.headers.get("X-Treg-Idempotent-Replay")):
        return
    body = out.get("body")
    detail = body.get("detail") if isinstance(body, dict) else None
    error = detail.get("error") if isinstance(detail, dict) else None
    if r.status_code == 402:
        if error == "route_max_cost":
            out["hint"] = ("The call exceeds its USD ceiling. Raise it with `max_cost_usd` if the budget allows, "
                           "or narrow the filters or result count if the endpoint supports them.")
        return
    if ep is None or ep.get("kind") == "hub":
        return
    if r.status_code == 422:
        if ep.get("kind") != "routed" or not isinstance(error, str):
            return
        controls = {k.lower(): str(v).strip().lower() for k, v in (headers or {}).items()
                    if k.lower() in (call_variant.ROUTE_HEADER, "x-treg-route-exclude")}
        try:
            recovery = _routed_recovery_hint(ep, detail, variant, controls)
        except (AttributeError, KeyError, TypeError):
            return
        if not recovery:
            return
        slot_kind, hint = recovery
        has_reason = bool(hint)
        if slot_kind == "body" and error in ("identity_incomplete", "invalid_identity", "catalog_parameter_invalid"):
            if template := _recovery_call_template(ep, slot_kind, variant=variant,
                                                   route_header=controls.get(call_variant.ROUTE_HEADER)):
                out["call_template"] = template
                hint = hint.rstrip(".") + ". Use the input shape from `call_template` and keep your other arguments."
        out["hint"] = hint or f"Check catalog_get(endpoint_id={call_variant.spell(ep['id'], variant)!r}) for inputs."
        return error, slot_kind, has_reason

    method = ep.get("method") or "GET"
    if isinstance(detail, str) and (detail.startswith(f"{ep['id']} ") or
                                    r.headers.get("X-Treg-Error-Code") == "catalog_parameter_invalid"):
        error = "method_mismatch" if detail.endswith(f"add --method {method}") else "catalog_parameter_invalid"
    if error not in ("catalog_parameter_invalid", "method_mismatch"):
        return
    if error == "method_mismatch":
        # Keep the caller's real arguments intact rather than suggesting a catalog example template.
        out["hint"] = f"Use method={method!r} and keep your original arguments."
        return error, "other", False

    try:
        parts = catalog_store.call_template_parts(ep, merge_path_params=True)
        slot_kind, reason = _parameter_guidance(ep, detail, parts)
    except Exception:  # noqa: BLE001 - guidance must preserve the relayed answer
        return
    if (template := _recovery_call_template(ep, slot_kind, variant=variant)):
        out["call_template"] = template
        hint = "Keep your original input values. Use `call_template` for the retry arguments."
    else:
        retry_id = call_variant.spell(ep["id"], variant)
        hint = f"Use catalog_get(endpoint_id={retry_id!r}) for the retry arguments."
    if slot_kind == "query_only":
        slot, _ = _mcp_argument_slots(parts)
        hint = f"This {method} endpoint takes query parameters in `{slot}={{...}}`, not a request body. {hint}"
    elif slot_kind == "url":
        slot = "params" if method in _PARAMS_AS_QUERY else "query"
        hint = f"Send path and query parameters in `{slot}={{...}}`. {hint}"
    elif slot_kind == "headers":
        hint = f"Check the request headers in `headers={{...}}`. {hint}"
    elif slot_kind == "body":
        inp_body = (ep.get("input") or {}).get("body")
        has_body_decl = bool(inp_body or (ep.get("test_request") or {}).get("body"))
        is_array = _call_body_kind(ep) == "array"
        shape = "[...]" if is_array else "{...}"
        if parts.body_type == "multipart":
            hint = f"Send multipart fields in `form={{...}}` and `uploads=[...]`. {hint}"
        elif method in _PARAMS_AS_QUERY:
            if has_body_decl:
                hint = f"Send the request body in `body={shape}`. {hint}"
            else:
                hint = f"This {method} endpoint takes query parameters in `params={{...}}`, not a request body. {hint}"
        elif parts.query_params:
            hint = f"Send path and query parameters in `query={{...}}` and the request body in `body={shape}`. {hint}"
        elif parts.body_type == "form":
            hint = f"Send the form body fields in `params={{...}}`. {hint}"
        else:
            kind = "JSON array" if is_array else "JSON object"
            hint = f"Send the {kind} body in `params={shape}`. {hint}"
    has_reason = bool(reason and "--query" not in reason and "--method" not in reason)
    if has_reason:
        reason = reason.removesuffix(".") + "."
        if len(reason) > 480:
            head = reason[:477].rpartition(", ")[0]
            reason = head + ", …" if "Accepted: " in head else reason[:479].rstrip() + "…"
        hint = f"{reason} {hint}"
    out["hint"] = hint
    return error, slot_kind, has_reason


@org_traffic.mcp_adapter("call_media")
async def _call_media_impl(
    endpoint_id: str, *, body: dict | list | str, headers: dict | None,
    idempotency_key: str | None, ctx: Context,
) -> Annotated[CallToolResult, MediaOut]:
    """Call one media-producing endpoint and preserve its bytes as native MCP audio."""
    if (entered := _call_tool_entered.get()) is not None:
        entered[0] = True
    started = time.monotonic()
    token = _bearer(ctx)
    refused = partial(_capture_call_refused, tool="call_media", started=started,
                      token=token, raw_endpoint_id=endpoint_id)
    if not token:
        refused("missing_token")
        problem = _need_token()
        return CallToolResult(
            content=[TextContent(type="text", text=json.dumps(problem))],
            structuredContent=problem, isError=True,
        )
    if _leaves_route(endpoint_id):
        refused("unsafe_endpoint_id")
        problem = _UNSAFE_ID_ERROR | {"endpoint_id": endpoint_id}
        return CallToolResult(
            content=[TextContent(type="text", text=json.dumps(problem))],
            structuredContent=problem, isError=True,
        )
    path, mark, inline = endpoint_id.partition("?")
    try:
        path, variant = call_variant.split(path)
    except call_variant.UnknownVariant as unknown:
        refused("unknown_call_variant")
        problem = {"error": str(unknown), "endpoint_id": endpoint_id}
        return CallToolResult(
            content=[TextContent(type="text", text=json.dumps(problem))],
            structuredContent=problem, isError=True,
        )
    headers, variant, conflict = _route_headers(path, headers, variant)
    endpoint_id = path + mark + inline
    if conflict:
        refused("route_variant_conflict")
        problem = {"error": conflict, "endpoint_id": endpoint_id}
        return CallToolResult(
            content=[TextContent(type="text", text=json.dumps(problem))],
            structuredContent=problem, isError=True,
        )
    extra_headers = {k: str(v) for k, v in (headers or {}).items()
                     if k.lower() not in ("x-treg-token", "x-treg-org", "authorization",
                                          "idempotency-key", "x-treg-meta", "x-treg-hints",
                                          "x-treg-end-user", "x-treg-mcp-caller", "x-treg-mcp-client",
                                          "x-treg-mcp-user-agent")}
    grant = await _call_grant(token, "POST", endpoint_id, ctx=ctx, refused=refused, variant=variant)
    if isinstance(grant, dict):
        return CallToolResult(
            content=[TextContent(type="text", text=json.dumps(grant))],
            structuredContent=grant, isError=True,
        )
    inbound_meta = (ctx.headers or {}).get("x-treg-meta") or (ctx.headers or {}).get("X-Treg-Meta")
    if inbound_meta:
        extra_headers["X-Treg-Meta"] = str(inbound_meta)
    if idempotency_key:
        extra_headers["Idempotency-Key"] = _header_idempotency_key(idempotency_key)
    kw: dict[str, Any] = {"headers": extra_headers} if extra_headers else {}
    if isinstance(body, str):
        kw["content"] = body.encode()
    else:
        kw["json"] = body
    try:
        url = _call_url("/call", endpoint_id)
    except httpx.InvalidURL:
        refused("invalid_url", team_slug=grant.team)
        raise
    audio_limit = 128 * 1024 if _is_hosted_chat_client(ctx.headers, _client_name(ctx)) else 3 * 1024 * 1024
    reply = await _run_call(token, grant, mcp_calls.REQUESTS.build_request("POST", url, **kw),
                            client_name="mcp", variant=variant, audio_limit=audio_limit)
    if forward_refusal := reply.outcome.get("forward_refusal"):
        refused(forward_refusal, team_slug=grant.team)
    response = reply.response
    metadata = _call_receipt(endpoint_id, reply)
    _apply_charge_receipt(metadata, response)
    cat = catalog_store.load()
    ep = cat.by_id.get(endpoint_id)
    _call_result_guidance(metadata, response, ep)
    mime = _response_mime(response)
    if response.is_success and mime.startswith("audio/"):
        delivery = await _answer_files(metadata, reply, audio=True)
        content = [TextContent(type="text", text=json.dumps(metadata, ensure_ascii=False))]
        if response.content and len(response.content) <= audio_limit:
            content.insert(0, AudioContent(type="audio", data=base64.b64encode(response.content).decode(),
                                           mimeType=mime))
            delivery = _Delivery("inline")
        _measure_answer(ctx, grant.team, reply, metadata, delivery)
        return CallToolResult(content=content, structuredContent=metadata)
    document = _body(response, binary_size=reply.binary_size)
    _apply_async_receipt(metadata, response, document, cat, ep)
    _apply_opted_out_receipt(metadata, response)
    metadata["body"] = document
    delivery = _Delivery("error", keep=True)
    if response.is_success:
        delivery = await _answer_files(metadata, reply, ctx=ctx, token=token)
    _call_refusal_guidance(metadata, reply, ep)
    _free_handoff_guidance(metadata, response, cat.by_id.get(path), tool="call_media", token=token, slug=grant.team)
    _call_rate_limit_hint(metadata, reply, ctx=ctx, variant=variant)
    metadata["body"] = metadata.pop("body")
    _measure_answer(ctx, grant.team, reply, metadata, delivery)
    return CallToolResult(
        content=[TextContent(type="text", text=json.dumps(metadata, ensure_ascii=False, default=str))],
        structuredContent=metadata, isError=response.status_code >= 400,
    )


@mcp.tool(
    description=("Use only for endpoints that return raw `audio/*` bytes directly, such as Fish Audio TTS. "
                 "Pass the request payload in `body` and any required `headers` for native MCP AudioContent. "
                 "Use `call` for all JSON responses, including image and video generation and audio URLs or base64."),
    annotations=_CALLS,
)
async def call_media(
    endpoint_id: str, body: dict | list | str, ctx: Context,
    headers: dict | None = None, idempotency_key: str | None = None,
) -> Annotated[CallToolResult, MediaOut]:
    return await _call_media_impl(
        endpoint_id, body=body, headers=headers, idempotency_key=idempotency_key,
        ctx=ctx,
    )


@_db_tool
async def _resources_list_impl(
    provider: str, kind: str, ctx: Context,
) -> ResourcesOut:
    token = _bearer(ctx)
    with _tool_usage("resources_list", token) as usage:
        if refused := _not_for_end_users(ctx):
            usage.outcome = "end_user_blocked"
            return refused
        if not token:
            usage.outcome = "missing_token"
            return _need_token()
        from .api import app  # deferred: bootstrap imports THIS module while assembling api:app
        from .application import provider_resources as provider_resource_app

        grant = await _grant(token)
        _, slug, problem = await _resolve_org(grant)
        usage.team_slug = slug
        if problem:
            usage.outcome = "org_error"
            return problem
        try:
            listed = await provider_resource_app.list_for_caller(
                await _member(grant, slug), provider=provider, kind=kind, include_deleted=False, source="auto",
                upstream_client=app.state.http, client_ip=_caller_ip.get() or "?", client_name="mcp")
        except HTTPException as exc:
            return {"error": "could not list provider resources", **_refusal(exc)}
        except provider_resource_app.ResourceListFailed as exc:
            return {"error": "could not list provider resources", "detail": {"detail": exc.detail}}
        count = len(listed.resources)
        usage.count = count
        usage.result_source = listed.source
        usage.outcome = "ok"
        return {"team": slug, "source": listed.source, "count": count, "resources": listed.resources}


@_read_tool_with_org_hint(
    description=("List durable resources created with treg-provided provider credentials for the "
                 "current team. Filter with provider='fishaudio', kind='voice' or "
                 "provider='crawl4ai', kind='monitor' or provider='computesdk', kind='sandbox' "
                 "(running ones, each with `seconds_left`)."),
)
async def resources_list(
    ctx: Context, provider: str = "", kind: str = "",
) -> ResourcesOut:
    return await _resources_list_impl(provider, kind, ctx)


_RECENT_CALL_FIELDS = ("call_ref", "endpoint_id", "status_code", "cost_charged_micro", "has_result",
                       "created_at", "async_task")


MCP_RESULT_PAGE_CHARS = 40_000
_RESULT_JSON_THREAD_CHARS = 64_000
_SMALL_CLIENT_OUTLINE_MIN_CHARS = 8_000
_SMALL_CLIENT_REPLY_BYTES = 8_192
_MAX_PAGE_PROJECTION_BYTES = 2_048
# Combined CallToolResult JSON budgets across structuredContent and the JSON-escaped text block.
_STANDARD_RESULT_ENVELOPE_BYTES = 4 * 1024 * 1024 + 512 * 1024
_CHAT_RESULT_ENVELOPE_BYTES = 224 * 1024
# Reserve the JSON-RPC wrapper and the MCP transport's serverInfo metadata.
_RESULT_ENVELOPE_OVERHEAD = 2048


def _is_hosted_chat_client(headers: Any, client_name: str = "") -> bool:
    headers = headers or {}
    ua = next((str(v) for k, v in headers.items() if k.lower() == "user-agent"), "").strip().lower()
    origin = next((str(v) for k, v in headers.items() if k.lower() == "origin"), "").strip().lower()
    if client_name.strip().lower() in {"claude.ai", "chatgpt"} or ua.partition("/")[0] in {"claude-ai", "claude.ai", "chatgpt"}:
        return True
    return (ua.startswith("openai-mcp/") or ua == "claude-user" or "claude-user/" in ua
            or origin == "https://claude.ai" or client_name.strip().lower() in ("claude-ai", "openai-mcp"))


def _interactive_host(ctx: Context | None) -> str:
    if ctx is None:
        return ""
    name, ua = _host_of(ctx, ctx.headers or {})
    if _is_hosted_chat_client(ctx.headers, name):
        return "chat"
    for label in (name, ua):
        agent = label.strip().lower().partition("/")[0]
        if agent in {"codex", "codex-mcp-client", "codex_cli_rs"}:
            return "codex"
        if agent in {"claude-code", "claude code", "cursor", "cursor-vscode"}:
            return "editor"
    return ""


_DOWNLOAD_HINT = "Give the user downloads[0].url or save it with curl. No token needed until expires_at."


def _add_hint(out: dict, hint: str) -> None:
    out["hint"] = f"{out['hint']} {hint}" if out.get("hint") else hint


class _Delivery(NamedTuple):
    mode: str
    lift_eligible: bool = False
    keep: bool = False


def _measure_answer(ctx: Context, slug: str | None, reply: mcp_calls.Reply,
                    out: dict, delivery: _Delivery) -> None:
    try:
        if not analytics.enabled():
            return
        r = reply.response
        body_bytes = reply.binary_size if reply.binary_size is not None else len(r.content)
        files = len(out.get("downloads") or [])
        ref = out.get("call_id")
        ep = catalog_store.load().by_id.get(out["endpoint_id"].partition("?")[0])
        settings = get_settings()
        keep = (delivery.keep or delivery.lift_eligible or files or out.get("upstream_failed")
                or reply.outcome.get("local_saturated") is True
                or reply.binary_size is not None or isinstance(out.get("body"), _Binary)
                or mcp_calls.binary_mime(_response_mime(r))
                or (ep or {}).get("platform") in catalog_store.GENERATED_MEDIA_PLATFORMS)
        if keep:
            weight = 1.0
        else:
            percent = settings.mcp_answer_rendered_sample_percent
            if body_bytes >= _CHAT_RESULT_ENVELOPE_BYTES:
                percent = max(percent, settings.mcp_answer_rendered_large_sample_percent)
            weight = analytics.sample_weight(percent, key=ref.partition(":")[0] if ref else None)
        if weight is None:
            return
        # The stateless MCP transport runs the handler and the ASGI sender in separate tasks.
        ctx.request_context.request.scope["treg.answer_rendered"] = (slug, _caller_host.get(), {
            "call_ref": ref, "endpoint_id": ep["id"] if ep else None, "body_bytes": body_bytes,
            "delivery_mode": delivery.mode, "lift_eligible": delivery.lift_eligible,
            "files": files, "sample_weight": weight,
        })
    except Exception:  # noqa: BLE001
        pass


async def _answer_files(out: dict, reply: mcp_calls.Reply, *, ctx: Context | None = None,
                        token: str = "", audio: bool = False) -> _Delivery:
    body, call_id = out.get("body"), out.get("call_id")
    binary = audio or isinstance(body, _Binary)
    r, org_id = reply.response, reply.files_org_id
    copy = reply.answer_copy
    eligible = False
    if call_id and org_id is not None and reply.files_provider:
        if binary and copy is None and reply.binary_size is None and r.content:
            raw = platform_answer_mask(reply.files_provider).mask(r.content)
            copy = media_app.start_answer_copy(
                org_id=org_id, call_id=call_id, content_type="application/octet-stream",
                size=len(raw), body=raw, ttl_s=get_settings().answer_copy_ttl_s)
        elif isinstance(body, (dict, list)) and not binary and _interactive_host(ctx):
            try:
                eligible = analytics.enabled() and mcp_files.lift_eligible(body, len(r.content))
            except Exception:  # noqa: BLE001
                pass
            if output_experiments.arms(token).get("mcp_media_lift") == "lift":
                files = await mcp_files.lift(body, org_id=org_id, call_id=call_id, provider=reply.files_provider)
                if files:
                    out["downloads"] = files
                    _add_hint(out, "Give the user the file URLs in downloads or save them with curl before expires_at.")
                    return _Delivery("lifted", eligible)
    if not binary and len(r.content) <= get_settings().archive_max_body_bytes:
        return _Delivery("inline", eligible)
    if call_id and reply.replay_org_id is not None:
        ep = catalog_store.load().by_id.get(out["endpoint_id"].partition("?")[0])
        if ep and not answer_copy_forbidden(ep):
            copy = media_app.find_answer(call_id, org_id=reply.replay_org_id)
    if copy is not None:
        try:
            row = await asyncio.wait_for(asyncio.shield(copy), timeout=mcp_files.COPY_WAIT_S)
        except TimeoutError:
            _add_hint(out, f"Still saving. Check call_result(call_id={call_id!r}) for the download link.")
            return _Delivery("error", eligible, keep=True)
        except Exception:  # noqa: BLE001 - losing a download must not lose the paid answer
            row = None
        if row is not None:
            out["downloads"] = [mcp_files.download(row)]
            _add_hint(out, _DOWNLOAD_HINT)
            return _Delivery("file" if binary else "stored", eligible)
    if binary:
        _add_hint(out, "Could not save the file. No download link was created." if copy is not None else
                  "File storage is unavailable or disabled for this call. Use the CLI or HTTP for raw bytes.")
    return _Delivery("error", eligible, keep=True) if binary or copy is not None else _Delivery("inline", eligible)


def _large_answer_hint(out: dict, r: httpx.Response, ctx: Context | None) -> None:
    if len(r.content) <= 40_000 or not (call_id := out.get("call_id")):
        return
    limit = {"chat": 100_000, "codex": 40_000}.get(_interactive_host(ctx))
    if limit is None or len(r.content) <= limit:
        return
    body = out["body"]
    if isinstance(body, str):
        size = len(body)
    elif out.get("projection", {}).get("applied") or any("path" in item for item in out.get("downloads", [])):
        size = len(jsontext.dumps(body, separators=(",", ":")))
    else:
        size = len(r.content) if len(r.content) > 4 * limit else len(r.text)
    if size > limit:
        if isinstance(body, (dict, list)):
            _add_hint(out, f"If cut off, use call_result(call_id={call_id!r}, fields=[...]) for selected JSON fields.")
        else:
            _add_hint(out, f"If cut off, use call_result(call_id={call_id!r}) and follow page.next_offset.")


def _result_envelope_bytes(ctx: Context) -> int:
    return (_CHAT_RESULT_ENVELOPE_BYTES if _is_hosted_chat_client(ctx.headers, _client_name(ctx))
            else _STANDARD_RESULT_ENVELOPE_BYTES)


def _call_result_wire_bytes(out: Mapping[str, Any]) -> int:
    text = json.dumps(out, indent=2, ensure_ascii=False, default=str)
    structured = jsontext.dumps_bytes(out, separators=(",", ":"))
    return len(structured) + len(jsontext.dumps_bytes(text)) + _RESULT_ENVELOPE_OVERHEAD


def _fit_result_page(out: CallResultOut, call_id: str, limit: int, *, projected: bool = False,
                     retry_hint: str = "") -> None:
    result = out["result"]
    page = out["page"]
    response = result["response"]
    text = response["body_text"]
    start, total = response["offset"], response["total_chars"]
    if isinstance(req := result.get("request"), dict):
        if (sent := req.get("body_text")) and len(sent) > 4096:
            req.update(body_text=sent[:4096], truncated=True)
        if isinstance(req_url := req.get("url"), str) and len(req_url) > 2048:
            req.update(url=req_url[:2048], truncated=True)

    def set_prefix(length: int) -> None:
        end = min(start + length, total)
        response.update(body_text=text[:length], next_offset=end if end < total else None)
        page.update(_result_page(result, call_id, projected=projected, has_outline=bool(out.get("outline"))))
        page["note"] += retry_hint

    def fit() -> int:
        lo, hi = 0, len(text)
        while lo < hi:
            mid = (lo + hi + 1) // 2
            set_prefix(mid)
            if _call_result_wire_bytes(out) <= limit:
                lo = mid
            else:
                hi = mid - 1
        set_prefix(lo)
        return lo

    if _call_result_wire_bytes(out) <= limit:
        return
    if fit() > 0:
        return
    if result.get("request") not in (None, {"truncated": True}):
        result["request"] = {"truncated": True}
        if fit() > 0:
            return
    if out.get("outline") and _call_result_wire_bytes(out) > limit:
        del out["outline"]
        fit()


def _fit_recent_calls(out: CallResultOut, limit: int) -> None:
    calls = out.get("calls")
    if not isinstance(calls, list):
        return
    out["detail"] = "Showing the newest calls that fit the MCP budget; pass a smaller limit."
    while calls and _call_result_wire_bytes(out) > limit:
        calls.pop()


def _result_page(result: dict, call_id: str, *, projected: bool = False, has_outline: bool = False) -> dict | None:
    response = result.get("response") if isinstance(result, dict) else None
    if not isinstance(response, dict) or "total_chars" not in response:
        return None
    start, total, nxt = response["offset"], response["total_chars"], response["next_offset"]
    end = nxt if nxt is not None else total
    note = f"characters {min(start, total)}-{end} of {total}; "
    if nxt is None:
        note += "this is the last page"
    elif projected:
        note += (f"repeat call_result with offset={nxt} and the same fields and max_items. "
                 "Join the pages' body_text in order for the whole projection")
    else:
        note += (f"the rest: call_result(call_id={call_id!r}, offset={nxt}). Join the pages' body_text in "
                 "order for the whole answer")
    if has_outline:
        note += ". Use the outline with fields and max_items to read only the JSON you need"
    return {"offset": start, "total_chars": total, "next_offset": nxt, "note": note + "."}


def _small_client_page_hint(out: CallResultOut, call_id: str, *, projected: bool) -> str:
    page, outline = out["page"], out.get("outline")
    response = out["result"]["response"]
    text = response["body_text"]
    if not text:
        return ""
    # The MCP text block renders the page and outline before the body, with two-space indentation.
    metadata = dict(takewhile(lambda item: item[0] != "body_text", response.items()))

    def size(page: dict, outline: dict | None, text: str) -> int:
        prefix = {"team": out["team"]}
        if out.get("downloads"):
            prefix.update(downloads=out["downloads"], hint=out["hint"])
        prefix["page"] = page
        if outline is not None:
            prefix["outline"] = outline
        prefix["result"] = {"response": {**metadata, "body_text": text}}
        return len(jsontext.dumps_bytes(prefix, indent=2, default=str))

    if len(text) <= _SMALL_CLIENT_REPLY_BYTES and size(page, outline, text) <= _SMALL_CLIENT_REPLY_BYTES:
        return ""
    lo, hi = 0, min(len(text) - 1, _SMALL_CLIENT_REPLY_BYTES)
    if not projected and page["offset"] == 0 and outline is None:
        # A shorter first page could make an originally single-page JSON answer eligible for an outline.
        hi = min(hi, _SMALL_CLIENT_OUTLINE_MIN_CHARS - 1)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        retry_outline = outline if mid >= _SMALL_CLIENT_OUTLINE_MIN_CHARS else None
        retry_response = {**response, "next_offset": page["offset"] + mid}
        retry_page = {**page, **_result_page({"response": retry_response}, call_id, projected=projected,
                                            has_outline=retry_outline is not None)}
        if size(retry_page, retry_outline, text[:mid]) <= _SMALL_CLIENT_REPLY_BYTES:
            lo = mid
        else:
            hi = mid - 1
    if lo:
        return f" If your client cut this reply, retry with max_chars={lo} to fit the body in 8 KiB."
    return " If your client cut this reply, ask again with a smaller max_chars." if len(text) > 1 else ""


def _attach_projection_meta(
    page: dict[str, Any], missing: list[str], truncated: list[dict[str, Any]],
) -> None:
    """Keep projection metadata compact ahead of body_text so small clients still see the body."""
    budget = _MAX_PAGE_PROJECTION_BYTES
    kept_missing: list[str] = []
    for item in missing:
        trial = [*kept_missing, item]
        if len(jsontext.dumps_bytes({"missing_fields": trial}, indent=2)) <= budget:
            kept_missing = trial
        else:
            break
    if kept_missing:
        page["missing_fields"] = kept_missing
    if len(kept_missing) < len(missing):
        page["missing_fields_omitted"] = len(missing) - len(kept_missing)
    used = (len(jsontext.dumps_bytes(
        {k: page[k] for k in ("missing_fields", "missing_fields_omitted") if k in page}, indent=2))
        if missing else 0)
    rem = max(0, budget - used)
    kept_truncated: list[dict[str, Any]] = []
    for item in truncated:
        trial = [*kept_truncated, item]
        if len(jsontext.dumps_bytes({"truncated_arrays": trial}, indent=2)) <= rem:
            kept_truncated = trial
        else:
            break
    if kept_truncated:
        page["truncated_arrays"] = kept_truncated
    if len(kept_truncated) < len(truncated):
        page["truncated_arrays_omitted"] = len(truncated) - len(kept_truncated)


def _response_first(result: Any) -> Any:
    """The answer ahead of the request it answered: a saved request body can be tens of KB, and a
    client that keeps only the start of a reply must still see the answer."""
    if not isinstance(result, dict) or "response" not in result:
        return result
    return {"response": result["response"], **{k: v for k, v in result.items() if k != "response"}}


END_USER_CALLS_NOTE = (
    "This session acts for one end user: the list holds only that end user's calls of the last 7 days. "
    "An older one of theirs is still readable by its call_id.")


def _file_class(mime: str) -> str:
    mime = mime.partition(";")[0].strip().lower()
    major, _, subtype = mime.partition("/")
    if major in ("image", "video", "audio"):
        return major
    if subtype == "json" or subtype.endswith("+json"):
        return "json"
    return "pdf" if mime == "application/pdf" else "other"


def _capture_call_result(
    token: str, *, started: float, slug: str | None, outcome: str, reading: bool, read: dict | None,
    failure_kind: str | None, http_status: int | None,
    offset: int, max_chars: int, page: dict | None, fields: list[str] | None,
    max_items: int | None, has_outline: bool, downloads: list[DownloadOut] | None,
) -> None:
    if not analytics.enabled():
        return
    try:
        from .application.call_history import RESULT_PAGE_MAX_CHARS, unavailable_reason

        limit = max(1, min(max_chars, RESULT_PAGE_MAX_CHARS)) if reading else None
        matched_call_id = (read.get("call_ref") or read.get("call_id")) if read is not None else None
        files = downloads or []
        indexes = []
        for item in files:
            token_path = urlsplit(item["url"]).path.rsplit("/", 1)[-1]
            ref = media_app.answer_reference(media_app.token_from_path(token_path))
            indexes.append(ref[1] if ref else -1)
        _capture_mcp_event("mcp_call_result_called", token, {
            "mode": "read" if reading else "list",
            "call_id": matched_call_id,
            "call_ref": matched_call_id,
            "has_download": bool(files),
            "files": len(files),
            "file_indexes": indexes,
            "file_classes": [_file_class(item["mime_type"]) for item in files],
            "outcome": outcome,
            "failure_kind": failure_kind,
            "http_status": http_status,
            "stored": bool(read.get("stored")) if read is not None else None,
            "routed": read.get("credential_tier") == "routed" if read is not None else None,
            "unavailable_reason": unavailable_reason(read) if read is not None else None,
            "paged": bool(reading and offset > 0),
            "has_more": page["next_offset"] is not None if reading and outcome == "ok" and page is not None else None,
            "max_chars": limit,
            "projected": bool(fields or max_items is not None),
            "has_outline": has_outline,
            "fields_count": len(fields) if isinstance(fields, list) else 0,
            "max_items": (max_items if type(max_items) is int and 1 <= max_items <= jsonshape.MAX_ITEMS_LIMIT
                          else None),
            "duration_ms": _elapsed_ms(started),
        }, team_slug=slug)
    except Exception:  # noqa: BLE001 - telemetry must not interrupt the read
        pass


def _project_result_text(
    text: str, fields: list[str] | None, max_items: int | None,
) -> tuple[str, list[str], list[dict[str, Any]]]:
    value, missing, truncated = jsonshape.project_json(jsonshape.parse_json(text), fields=fields, max_items=max_items)
    return jsonshape.dump_json(value), missing, truncated


def _outline_result_text(text: str) -> dict[str, Any]:
    return jsonshape.build_outline(jsonshape.parse_json(text))


def _task_submission_id(raw_ref: str) -> str | None:
    if ":" not in raw_ref:
        return raw_ref
    if re.fullmatch(r"[^:]+:r\d+", raw_ref):
        return raw_ref.partition(":")[0]
    return None


@_db_tool
async def _call_result_impl(call_id: str, limit: int, ctx: Context, *, offset: int = 0,
                            max_chars: int = MCP_RESULT_PAGE_CHARS, fields: list[str] | None = None,
                            max_items: int | None = None) -> CallResultOut:
    started = time.monotonic()
    token = ""
    slug = None
    page = None
    failure_kind = None
    http_status = None
    result: CallResultOut = {}
    outcome = "error"
    try:
        token = _bearer(ctx)
        if not token:
            outcome = "missing_token"
            return _need_token()
        from .application.call_history import RESULT_PAGE_MAX_CHARS, answer_copy

        if (fields is not None or max_items is not None) and not call_id:
            outcome = "invalid_params"
            return {"error": "fields and max_items require call_id"}
        try:
            jsonshape.validate_projection(fields, max_items)
        except ValueError as exc:
            outcome = "invalid_params"
            return {"error": str(exc)}

        projected = bool(fields or max_items is not None)
        start = max(0, offset)
        max_chars = max(1, min(max_chars, RESULT_PAGE_MAX_CHARS))
        if call_id and not _plain_id(call_id):
            outcome = "invalid_id"
            return {"error": "call_id must be the call_id a call returned, or a row id from this list"}
        envelope_limit = _result_envelope_bytes(ctx)
        grant = await _grant(token)
        _, slug, problem = await _resolve_org(grant)
        if problem:
            outcome = "org_error"
            failure_kind = _org_failure_kind(problem)
            return problem
        try:
            caller = await _member(grant, slug)
        except HTTPException as exc:
            http_status = exc.status_code
            failure_kind = _member_failure_kind(http_status)
            return {"error": "could not read the call" if call_id else "could not list recent calls",
                    **_refusal(exc)}
        end_user = _caller_end_user.get()
        if call_id:
            status, body = await _call_history(caller, end_user, call_id, offset=0 if projected else start,
                                               limit=RESULT_PAGE_MAX_CHARS if projected else max_chars)
        else:
            status, body = await _call_history(caller, end_user, None, limit=max(1, min(limit, 50)))
        if status != 200:
            if status == 404:
                outcome = "not_found"
            else:
                http_status = status
                reason = body.get("report_busy") if isinstance(body, dict) else None
                failure_kind = f"report_{reason}" if reason in ("busy", "timeout", "conflict") else "history_failed"
            return {"error": "could not read the call" if call_id else "could not list recent calls",
                    "detail": body}

        if call_id:
            if not isinstance(body, dict):
                failure_kind, http_status = "history_failed", status
                return {"error": "could not read the call", "detail": body}
            missing, truncated = [], []
            stored = body.get("stored")
            if stored is False and body.get("note") == "not stored yet: the async task is still pending":
                candidate = _task_submission_id(body.get("call_ref") or call_id)
                if candidate:
                    task = await tasks_app.find(candidate, caller, end_user)
                    if task is not None and tasks_app.pollable(task):
                        body["note"] += f". Call task_status(call_id={candidate!r}) to check it."
            response = (body.get("response") or {}) if stored else {}
            text = response.get("body_text")
            if stored and body.get("download_url") and end_user is None:
                result = {"team": slug, "downloads": [{
                    "url": body["download_url"], "mime_type": body["content_type"],
                    "bytes": body["size_bytes"], "expires_at": body["expires_at"],
                }], "hint": _DOWNLOAD_HINT, "result": _response_first(body)}
                outcome = "ok"
                return result
            if projected and stored:
                if text is None:
                    outcome = "non_json"
                    media_type = response.get("media_type") or "binary"
                    return {"error": "fields_need_json",
                            "detail": f"Stored response is not UTF-8 JSON ({media_type}); "
                                      "omit fields and max_items."}
                if response["next_offset"] is not None:
                    outcome = "too_large"
                    return {"error": "fields_need_json",
                            "detail": "Stored response exceeds the projection size limit; "
                                      "omit fields and max_items and read with offset and max_chars."}
                try:
                    project = partial(_project_result_text, text, fields, max_items)
                    text, missing, truncated = (
                        await asyncio.to_thread(project) if len(text) > _RESULT_JSON_THREAD_CHARS else project())
                except (jsonshape.JSONDepthError, jsonshape.JSONNumberError) as exc:
                    outcome = "unsupported_json"
                    return {"error": "fields_need_json",
                            "detail": f"{exc}; omit fields and max_items and read with offset and max_chars."}
                except json.JSONDecodeError:
                    outcome = "non_json"
                    return {"error": "fields_need_json",
                            "detail": "Stored response is not JSON; omit fields and max_items "
                                      "and read with offset and max_chars."}
                total = len(text)
                end = min(start + max_chars, total)
                response.update(body_text=text[start:end], offset=start, total_chars=total,
                                next_offset=end if end < total else None)
                if start > 0:
                    body["request"] = None

            page = _result_page(body, call_id, projected=projected)
            if page is not None and (missing or truncated):
                _attach_projection_meta(page, missing, truncated)
            answer = _response_first(body)
            result = {"team": slug, "page": page, "result": answer}
            if (page is not None and start == 0 and end_user is None
                    and (page["next_offset"] is not None or _call_result_wire_bytes(result) > envelope_limit)):
                try:
                    async with asyncio.timeout(mcp_files.COPY_WAIT_S):
                        copy = await answer_copy(caller, body)
                except Exception:  # noqa: BLE001 - keep the authorized page on storage failure
                    copy = None
                if copy is not None:
                    result = {"team": slug, "downloads": [mcp_files.download(copy)], "hint": _DOWNLOAD_HINT,
                              "page": page, "result": answer}
            retry_hint = ""
            if page is not None:
                retry_hint = _small_client_page_hint(result, call_id, projected=projected)
                page["note"] += retry_hint
            if (not projected and start == 0 and max_chars >= _SMALL_CLIENT_OUTLINE_MIN_CHARS and stored
                    and text is not None and jsonshape.looks_like_json_prefix(text)
                    and response.get("total_chars", 0) <= RESULT_PAGE_MAX_CHARS
                    and (response["next_offset"] is not None or _call_result_wire_bytes(result) > envelope_limit)):
                full_text = text if response["next_offset"] is None else None
                if full_text is None:
                    try:
                        full_status, full_body = await _call_history(caller, end_user, call_id, offset=0,
                                                                     limit=RESULT_PAGE_MAX_CHARS)
                    except Exception:  # noqa: BLE001 - keep the first page already fetched
                        full_status, full_body = None, None
                    full_response = (full_body.get("response") or {}) if isinstance(full_body, dict) else {}
                    if full_status == 200 and full_response.get("next_offset") is None:
                        full_text = full_response.get("body_text")
                if full_text is not None:
                    try:
                        outline = (await asyncio.to_thread(_outline_result_text, full_text)
                                   if len(full_text) > _RESULT_JSON_THREAD_CHARS else _outline_result_text(full_text))
                    except ValueError:
                        pass
                    else:
                        page.update(_result_page(body, call_id, has_outline=True))
                        result["outline"] = outline
                        result["result"] = result.pop("result")
                        retry_hint = _small_client_page_hint(result, call_id, projected=projected)
                        page["note"] += retry_hint

        if call_id:
            if page is not None and _call_result_wire_bytes(result) > envelope_limit:
                _fit_result_page(result, call_id, envelope_limit, projected=projected, retry_hint=retry_hint)
        else:
            rows = body if isinstance(body, list) else []
            result = {
                "team": slug,
                **({"note": END_USER_CALLS_NOTE} if _inbound_end_user(ctx) is not None else {}),
                "calls": [
                    {"call_id": c.get("call_ref"), **{k: c.get(k) for k in _RECENT_CALL_FIELDS if k != "call_ref"}}
                    for c in rows],
            }
            if _call_result_wire_bytes(result) > envelope_limit:
                _fit_recent_calls(result, envelope_limit)
        outcome = "ok"
        return result
    except BaseException as exc:
        outcome = "error"
        if isinstance(exc, asyncio.CancelledError):
            failure_kind = "cancelled"
        elif isinstance(exc, old_calls.OldCallsUnavailable):
            failure_kind, http_status = "old_calls_unavailable", 503
        elif answers_db_busy(exc):
            failure_kind, http_status = "db_pool", 503
        else:
            failure_kind = "unexpected_exception"
        raise
    finally:
        _capture_call_result(token, started=started, slug=slug, outcome=outcome, reading=bool(call_id),
                             read=result.get("result") if outcome == "ok" else None,
                             failure_kind=failure_kind, http_status=http_status,
                             offset=offset, max_chars=max_chars, page=page, fields=fields, max_items=max_items,
                             has_outline=bool(result.get("outline")),
                             downloads=result.get("downloads") if outcome == "ok" else None)


async def _call_history(caller: Caller, end_user: str | None, call_id: str | None, **page) -> tuple[int, Any]:
    """The caller's GET /calls/{call_id}/result or GET /calls answer."""
    from .application import call_history
    from .infra.db import ReportBusy

    if call_id is None:
        try:
            return 200, await call_history.recent(caller, end_user=end_user, **page)
        except ReportBusy as exc:
            return 429, report_busy(exc)
    try:
        async with session_maker() as db:
            return 200, await call_history.result(db, caller, call_id, end_user=end_user, **page)
    except call_history.CallNotFound:
        return 404, {"detail": "no call with that id"}


def _coerce_max_items(value: Any) -> int | None:
    if value is None or type(value) is int:
        return value
    if isinstance(value, float) and math.isfinite(value) and value.is_integer():
        return int(value)
    raise ValueError("max_items must be an integer")


@_read_tool_with_org_hint(
    description=(
        "Recover a call you already made, typically one whose answer never reached you (your client "
        "timed out or the connection dropped while treg finished it). Without `call_id`: this team's "
        "latest calls, newest first, with call_id, endpoint, status, charge and a direct archive "
        "indicator (`has_result`). With `call_id`, read the stored answer. For a completed routed "
        "call, try its ID even if has_result is false. The response holds the served provider's "
        "raw answer when available. Apply fields directly to that answer. "
        "A long answer comes in pages of `max_chars` characters: `page` says how long it is and "
        "which `offset` reads the next page. The first page of a long JSON answer can include an "
        "`outline` of its largest fields. With `call_id`, use `fields` (up to 20 paths such as "
        "`title` or `items[].name`) to select fields and `max_items` (1-500) to cap each array. "
        "Repeat the same projection arguments when paging with `offset`. "
        "Reading costs nothing; check here before calling again, so a finished call is not paid twice."
    ),
)
async def call_result(ctx: Context, call_id: str = "", limit: int = 10, offset: int = 0,
                      max_chars: int = MCP_RESULT_PAGE_CHARS, fields: list[str] | None = None,
                      max_items: Annotated[int | None, BeforeValidator(_coerce_max_items)] = None) -> CallResultOut:
    return await _call_result_impl(call_id, limit, ctx, offset=offset, max_chars=max_chars,
                                   fields=fields, max_items=max_items)


_CALL_ID_MAX = 128
_TASK_DETAIL_BYTES = 2 * 1024


def _cap_task_detail(detail: Any) -> Any:
    encoded = jsontext.dumps_bytes(detail, separators=(",", ":"))
    if len(encoded) <= _TASK_DETAIL_BYTES:
        return detail
    text = detail if isinstance(detail, str) else encoded[:_TASK_DETAIL_BYTES].decode("utf-8", "ignore")
    lo, hi = 0, min(len(text), _TASK_DETAIL_BYTES)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if len(jsontext.dumps_bytes(text[:mid] + "...")) <= _TASK_DETAIL_BYTES:
            lo = mid
        else:
            hi = mid - 1
    return text[:lo] + "..."


def _task_artifact_hint(result_url: str | None, fetch_call: str | None, ttl_note: str | None) -> str:
    if result_url:
        return "Download result_url promptly." + (" See ttl_note for expiry." if ttl_note else "")
    if fetch_call:
        return "Pass the decoded fetch_call JSON as arguments to call."
    return ""


def _task_omission_hint(out: TaskStatusOut, stored_ref: str | None, routed: bool) -> str:
    artifact = _task_artifact_hint(out.get("result_url"), out.get("fetch_call"), out.get("ttl_note"))
    if stored_ref:
        target = "routed child" if routed else "submission"
        recovery = (f"Once settled, read the {target}'s answer with call_result(call_id={stored_ref!r}). "
                    "Use the outline to choose fields, or use max_items.")
    else:
        recovery = ("Own-key tasks have no stored terminal snapshot. Use the original poll_call "
                    f"or GET /tasks/{out['call_id']} for the full poll response.")
    return f"{artifact} {recovery}" if artifact else recovery


def _fit_task_status(out: TaskStatusOut, limit: int, *, stored_ref: str | None, routed: bool) -> TaskStatusOut:
    if "detail" in out:
        out["detail"] = _cap_task_detail(out["detail"])
    if _call_result_wire_bytes(out) <= limit:
        return out
    if "result" in out:
        del out["result"]
        out["result_omitted"] = True
        out["hint"] = _task_omission_hint(out, stored_ref, routed)
        if _call_result_wire_bytes(out) <= limit:
            return out
    artifacts = {key: _call_result_wire_bytes({key: out[key]}) for key in ("fetch_call", "result_url") if key in out}
    for key in sorted(artifacts, key=artifacts.__getitem__, reverse=True):
        del out[key]
        out["result_omitted"] = True
        out["hint"] = _task_omission_hint(out, stored_ref, routed)
        if _call_result_wire_bytes(out) <= limit:
            break
    return out


def _task_status_lookup_error(call_id: str, status: int, body: dict, headers: Mapping[str, str]) -> TaskStatusOut:
    errors = {
        401: ("unauthorized", body.get("hint") or _dead_mcp_key_problem()["hint"]),
        403: ("forbidden", "Check that the credential can access the team that submitted the task."),
    }
    error, hint = errors.get(status, ("task_status_failed", "Check the task lookup error before retrying."))
    out: TaskStatusOut = {"state": "error", "call_id": call_id}
    if status in (429, 503):
        delay = tasks_app._retry_delay(headers.get("Retry-After")) or tasks_app.DEFAULT_INTERVAL_S
        out["retry_after_s"] = delay
        hint = _task_poll_instruction(call_id, delay, server_wait=False)
    body, refusal_hint = _payment_refusal(status, headers, body)
    detail = body.get("detail")
    if isinstance(detail, dict):
        detail = detail.get("message") or detail
    out.update(error=error, detail=detail or f"Task lookup returned HTTP {status}.", hint=refusal_hint or hint)
    return out


def _task_status_view(call_id: str, looked: tasks_app.TaskLook) -> TaskStatusOut:
    view = looked.view
    state = view["state"]
    out: TaskStatusOut = {"state": state, "call_id": call_id}
    for key, value in (
        ("endpoint_id", view.get("endpoint_id")),
        ("task_id", view.get("task_shown", view.get("task_id"))),
        ("status", view.get("status_shown", view.get("status"))),
        ("warning", view.get("warning")),
    ):
        if value is not None:
            out[key] = value[:120] if key == "status" else value
    error = view.get("error") or {}
    by_treg = error.get("by") == "treg"
    capped = by_treg and tasks_app.is_cap_refusal(looked.refusal_kind)
    retryable = (error.get("retryable") and not capped) or (
        error.get("by") == "provider" and error.get("http_status") == 429)
    if state == "pending" or retryable:
        out["retry_after_s"] = view.get("retry_after") or _TASK_MIN_POLL_SECONDS
    if state == "failed":
        out["billed"] = view["billed"]
    response = view.get("response") or {}
    if type(cost := response.get("cost_micro")) is int and cost > 0:
        out["poll_cost_usd"] = round(cost / 1_000_000, 6)

    result_url = view.get("result_url")
    ttl_note = view.get("ttl_note")
    fetch = view.get("fetch")
    fetch_call = _catalog_call_args(fetch["endpoint"], "GET", ((fetch["name"], fetch["value"]),)) if fetch else None
    if error:
        out["error"] = error["kind"]
        detail = error["message"]
        hint = "Stop polling for now. " + _task_omission_hint(out, looked.stored_ref, looked.routed)
        if error["kind"] == "expired":
            hint = "Stop polling. The task has passed its maximum wait time."
        elif by_treg:
            body = jsontext.scrub_surrogates(json.loads(response["body"]))
            # The task view identifies refusals made by treg separately from upstream responses.
            body, refusal_hint = _payment_refusal(
                error["http_status"], {"X-Treg-Error": "1"}, body,
            )
            if body.get("detail") is not None:
                detail = body["detail"]
            if refusal_hint:
                hint = refusal_hint
            elif capped or (error["http_status"] == 429 and not retryable):
                hint = "Stop polling. A call cap or quota was reached."
                if looked.refusal_retry_after_s:
                    hint += f" The limit resets in {looked.refusal_retry_after_s} seconds."
            elif not retryable:
                hint = "Stop polling and resolve the refusal before checking this task again."
        out["detail"] = detail
    elif state == "failed":
        hint = "This task is final. Checking again will not change it. Resubmit only if the user wants to."
        if out["billed"]:
            hint += " This provider bills failed tasks."
    else:
        hint = _task_artifact_hint(result_url, fetch_call, ttl_note)
    if "retry_after_s" in out:
        hint = _task_poll_instruction(call_id, out["retry_after_s"],
                                      server_wait=state == "pending" and looked.free_owned_poll)
    if hint:
        out["hint"] = hint
    if ttl_note:
        out["ttl_note"] = ttl_note
    if result_url:
        out["result_url"] = result_url
    if fetch_call:
        out["fetch_call"] = fetch_call
    if view.get("result") is not None:
        out["result"] = view["result"]
    return out


async def _task_status_impl(call_id: str, ctx: Context, wait_seconds: int = 0) -> TaskStatusOut:
    started = time.monotonic()
    wait_seconds = max(0, min(wait_seconds, _TASK_MAX_WAIT_SECONDS))
    deadline = started + wait_seconds
    polls = 1
    token = ""
    slug = None
    outcome = "error"
    matched_call_id = poll_call_id = None
    safe_call_id = call_id if len(call_id) <= _CALL_ID_MAX else call_id[:_CALL_ID_MAX] + "..."
    out: TaskStatusOut = {"state": "error", "call_id": jsontext.scrub_surrogates(safe_call_id)}
    try:
        token = _bearer(ctx)
        if not token:
            out.update(_need_token(), hint="Authorize treg in your MCP client.")
            outcome = "error:not_authenticated"
            return out
        if not 1 <= len(call_id) <= _CALL_ID_MAX or not _plain_id(call_id):
            out.update(error="invalid_call_id", detail=f"Use a plain call_id of 1 to {_CALL_ID_MAX} characters.",
                       hint="Use the call_id returned by call or call_media when it submitted the task.")
            outcome = "error:invalid_call_id"
            return out
        grant = await _grant(token)
        _, slug, problem = await _resolve_org(grant)
        if problem:
            detail = problem.get("detail") or problem.get("teams") or problem["error"]
            out.update(error=problem["error"], detail=_cap_task_detail(detail),
                       hint=problem.get("hint", "Use a credential for the team that submitted the task."))
            outcome = "error:org_error"
            return out
        caller = await callers.member(grant.credential, slug or grant.team)
        origin = Origin(ip=_caller_ip.get(), asn=_caller_asn.get())
        client = _client_info(token, client_name="mcp", invites=False)
        options = CallOptions(meta=_inbound_meta(ctx).get("X-Treg-Meta"), end_user=_caller_end_user.get())
        while True:
            looked = await tasks_app.look(call_id, caller, _app().state.http, origin=origin, client=client,
                                          options=options, traffic=None)
            matched_call_id = call_id
            poll_call_id = looked.call_ref
            status = _task_status_view(call_id, looked)
            stored_ref, routed = looked.stored_ref, looked.routed
            if not wait_seconds or status["state"] != "pending" or not looked.free_owned_poll:
                break
            del looked
            step = max(_TASK_MIN_POLL_SECONDS, status.get("retry_after_s") or 0)
            if deadline - time.monotonic() < step:
                break
            await asyncio.sleep(step)
            if polls == 1:
                options = replace(options, free_owned_poll_only=True)
            polls += 1
        out = status
        outcome = f"error:{out['error']}" if "error" in out else out["state"]
        return _fit_task_status(out, _result_envelope_bytes(ctx), stored_ref=stored_ref, routed=routed)
    except tasks_app.TaskNotFound:
        outcome = "http:404"
        hint = ("Use the call_id from the call or call_media reply instead of async_task.task_id. "
                "If that reply included async_task.poll_call, pass its decoded JSON as arguments to call.")
        parent = _task_submission_id(call_id)
        if parent and parent != call_id:
            hint = f"Check the routed parent with task_status(call_id={parent!r})."
        out.update(error="task_not_found", detail="This team has no async task for that call_id.", hint=hint)
        return out
    except tasks_app.TaskNotPollable:
        outcome = "http:409"
        matched_call_id = call_id
        out.update(error="task_not_pollable", detail="The answer named no task to poll.",
                   hint=f"Re-read the answer with call_result(call_id={call_id!r}).")
        return out
    except HTTPException as exc:
        outcome = f"http:{exc.status_code}"
        out = _task_status_lookup_error(call_id, exc.status_code, _refusal(exc), exc.headers or {})
        out["detail"] = _cap_task_detail(out["detail"])
        return out
    except CallCrashed as crashed:
        raise crashed.__cause__ from None
    except Exception as exc:
        if isinstance(exc, CallSaturated):
            poll_call_id = exc.call_ref
            analytics.capture_fault(exc.__cause__, component="db_pool")
        elif answers_db_busy(exc):
            analytics.capture_fault(exc, component="db_pool")
        else:
            raise
        outcome = "http:503"
        out = _task_status_lookup_error(call_id, 503, SATURATED, SATURATED_HEADERS)
        return out
    finally:
        try:
            _capture_mcp_event("mcp_task_status_called", token, {
                "outcome": outcome,
                "endpoint_id": out.get("endpoint_id"),
                "call_ref": matched_call_id,
                "poll_call_id": poll_call_id,
                "wait_seconds": wait_seconds,
                "polls": polls,
                "retryable": out["state"] == "error" and "retry_after_s" in out,
                "result_omitted": out.get("result_omitted", False),
                "has_result_url": "result_url" in out,
                "has_fetch_call": "fetch_call" in out,
                "poll_charged": out.get("poll_cost_usd", 0) > 0,
                "duration_ms": _elapsed_ms(started),
            }, team_slug=slug)
        except Exception:  # noqa: BLE001 - telemetry must not interrupt the poll
            pass


@mcp.tool(
    description=(
        "Check an async task using the call_id returned by call or call_media. "
        "wait_seconds=0 (default) checks once immediately. Without local sleep, use wait_seconds=25 "
        f"(1-{_TASK_MAX_WAIT_SECONDS}) to wait on the server until the task finishes or the wait expires. "
        "Only free owned catalog polls repeat. "
        "Each check counts against daily call limits. Checking an owned catalog task carries no treg charge "
        "and can settle the original hold. Your provider bills own-key polls. poll_cost_usd appears only "
        "if treg billed the poll itself. While pending, follow the hint. "
        "On success, read result, download result_url or pass the decoded fetch_call JSON to call. "
        "Use call_result to re-read a stored answer."
    ),
    annotations=_TASK_STATUS,
    structured_output=True,
)
async def task_status(call_id: str, ctx: Context, wait_seconds: int = 0) -> Annotated[CallToolResult, TaskStatusOut]:
    out = jsontext.scrub_surrogates(await _task_status_impl(call_id, ctx, wait_seconds))
    return CallToolResult(content=[TextContent(type="text", text=jsontext.dumps(out, indent=2))],
                          structuredContent=out)


@mcp.tool(
    description=(
        "The team's prepaid balance in USD, and any spend currently in flight. Check it when a call "
        "is refused for funds, or before a job that will make many calls."
    ),
    annotations=_READS,
    structured_output=True
)
async def balance(ctx: Context) -> BalanceOut:
    return await _balance_impl(ctx)


@_db_tool
async def _balance_impl(ctx: Context) -> BalanceOut:
    token = _bearer(ctx)
    with _tool_usage("balance", token) as usage:
        if (refused := _not_for_end_users(ctx)):
            usage.outcome = "end_user_blocked"
            return refused
        if not token:
            usage.outcome = "missing_token"
            return _need_token()
        from .application import billing

        grant = await _grant(token)
        _, slug, problem = await _resolve_org(grant)
        usage.team_slug = slug
        if problem:
            usage.outcome = "org_error"
            usage.failure_kind = _org_failure_kind(problem)
            return problem
        try:
            caller = await _member(grant, slug)
        except HTTPException as exc:
            usage.http_status = exc.status_code
            usage.failure_kind = _member_failure_kind(exc.status_code)
            return {"error": "could not read the balance", **_refusal(exc)}
        async with session_maker() as db:
            body = await billing.balance_of(db, caller)
        whose = await _whose_grant(grant, slug, oauth=_oauth_claims(token) is not None)
        out = {
            **whose,
            "balance_usd": round((body.get("balance_micro") or 0) / 1_000_000, 6),
            "balance_micro": body.get("balance_micro"),
            "holds_micro": sum(int(h.get("amount_micro") or 0) for h in body.get("holds") or []),
        }
        if body.get("signup_credit_note"):
            out["hint"] = body["signup_credit_note"]
        usage.outcome = "ok"
        return out


@mcp.tool(
    description=(
        "What THIS team has registered and you can call without holding the credential: their own "
        "API keys, OAuth connections, vendor CLIs and skills. A team's own tool always wins over "
        "treg's catalog key, and those calls are never metered."
    ),
    annotations=_READS,
    structured_output=True
)
@_db_tool
async def my_tools(ctx: Context) -> MyToolsOut:
    token = _bearer(ctx)
    with _tool_usage("my_tools", token) as usage:
        if refused := _not_for_end_users(ctx):
            usage.outcome = "end_user_blocked"
            return refused
        if not token:
            usage.outcome = "missing_token"
            return _need_token()
        from .domain.governance import access as access_policy

        grant = await _grant(token)
        org_id, slug, problem = await _resolve_org(grant)
        usage.team_slug = slug
        if problem:
            usage.outcome = "org_error"
            return problem
        try:
            caller = await _member(grant, slug)
        except HTTPException as exc:
            return {"error": "could not list the team's tools", **_refusal(exc)}
        async with session_maker() as db:
            tools = await access_policy.usable_tools_of(db, caller)
        whose = await _whose_grant(grant, slug, oauth=_oauth_claims(token) is not None)
        from .application.call.resolve import team_label
        out = {
            **whose,
            **({"team_label": team_label(org_id)} if org_id is not None else {}),
            "count": len(tools),
            "tools": [{"name": t.name, "base_url": t.base_url} for t in tools],
        }
        usage.count = out["count"]
        usage.outcome = "ok"
        return out


def _allowed_hosts() -> list[str]:
    """Which `Host` headers the transport will answer to.

    The SDK ships DNS-rebinding protection ON with an EMPTY allow-list, which rejects **everything**
    with a 421 — the default is unusable rather than merely strict, and it fails at request time, so
    a deploy looks healthy right up until the first tool call.

    The protection is real (it stops a web page from driving a localhost MCP server), so it stays on
    and the list is built instead: this deployment's own `public_url`, the loopback names a developer
    actually uses, and the in-process host the API calls itself on. `TREG_MCP_ALLOWED_HOSTS` adds
    more, comma-separated, for a deployment behind another name — the ngrok dev box, say, or a second
    domain.
    """
    hosts: list[str] = []
    public = urlsplit(get_settings().public_url).netloc
    if public:
        hosts += [public, public.split(":")[0]]
    # Every name the hosted service has answered to, symmetrically. A .mcp.json
    # pointed at either domain keeps working whichever one public_url currently names, which is
    # what makes an env-var rollback lossless.
    hosts += list(get_settings().public_host_aliases)
    # The SDK compares Host values EXACTLY, and `example.com:443` is a valid spelling of the
    # default-port form some clients send — so every bare https hostname also allows its :443 twin.
    hosts += [f"{h}:443" for h in hosts if ":" not in h and h not in ("localhost", "127.0.0.1")]
    hosts += ["localhost", "127.0.0.1", "treg.internal"]
    hosts += [h.strip() for h in os.environ.get("TREG_MCP_ALLOWED_HOSTS", "").split(",") if h.strip()]
    # a bare host and host:port are different header values, so allow the common local ports too
    hosts += [f"localhost:{p}" for p in ("8000", "18790")] + [f"127.0.0.1:{p}" for p in ("8000", "18790")]
    return sorted(dict.fromkeys(hosts))


def _allowed_origins() -> list[str]:
    """Which `Origin` headers the transport will answer to.

    `"*"` is NOT a wildcard here — the SDK compares origins literally, and only a `:*` port suffix is
    special. Setting `["*"]` therefore allowed exactly one origin, the literal string "*", and
    refused every browser with "Invalid Origin header". Nothing caught it: the test suite and every
    CLI client send no Origin at all, so the check never ran until a real page called /mcp/.

    So the list is built like `_allowed_hosts`: this deployment plus the loopback origins a developer
    uses, extended by `TREG_MCP_ALLOWED_ORIGINS`. A browser-based MCP client — including a web page
    like /connect-demo — needs its origin here to work at all.
    """
    origins: list[str] = []
    public = get_settings().public_url.rstrip("/")
    if public:
        origins.append(public)
    origins += [f"https://{h}" for h in get_settings().public_host_aliases]
    # Exact comparison again: allow the explicit-default-port spelling of every https origin.
    origins += [f"{o}:443" for o in origins
                if o.startswith("https://") and ":" not in o.removeprefix("https://")]
    origins += [f"http://localhost:{p}" for p in ("8000", "18790")]
    origins += [f"http://127.0.0.1:{p}" for p in ("8000", "18790")]
    origins += ["http://localhost", "http://127.0.0.1"]
    origins += [o.strip() for o in os.environ.get("TREG_MCP_ALLOWED_ORIGINS", "").split(",") if o.strip()]
    return sorted(dict.fromkeys(origins))


class NormalizeMCPPath:
    """Hosted Claude strips the final slash and does not follow redirects."""

    _PATHS = ("/mcp", "/mcp/", "/mcp/v2", "/mcp/v2/")

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and scope.get("path") in self._PATHS:
            scope = dict(scope, path="/mcp/", raw_path=b"/mcp/")
        return await self.app(scope, receive, send)


class RequireAuthForProtectedTools:
    """Answer 401 with `WWW-Authenticate` for any uncredentialed MCP request — eager, not lazy.

    A tool function can return an error dict, but it cannot set an HTTP status or a header — and the
    status and header are the whole point. The MCP spec has a protected resource reply **401** with
    `WWW-Authenticate: Bearer resource_metadata="…"`, because that header is how a client DISCOVERS it
    must authenticate and where to begin. A friendly English sentence inside a 200 tells a human what
    went wrong and tells a program nothing.

    **Every request, not just tool calls.** Every treg tool needs auth, so there is nothing to browse
    anonymously; the spec's canonical flow challenges the client's FIRST request (the `initialize`
    handshake) so OAuth runs before the session proceeds — which is what Stripe/Subframe/AuthKit MCP
    servers do, and what makes a client show "needs authentication" and prompt, rather than "Connected"
    with silent 200s on a server nothing works against. Only notifications and `ping` pass without a
    credential (see `_auth_verdict`); any other HTTP method is challenged the same way, then
    refused with 405 (`_refuse_non_post`). `.well-known/*` discovery is separate GET routes.

    Sits in front of the transport rather than inside it: this is an HTTP concern, and the SDK owns
    everything below.
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        if scope.get("method") != "POST":
            return await self._refuse_non_post(scope, receive, send)

        chunks: list[bytes] = []
        consumed_messages = []
        body_complete = False
        while True:
            msg = await receive()
            consumed_messages.append(msg)
            if msg["type"] != "http.request":
                break
            chunks.append(msg.get("body", b""))
            if not msg.get("more_body", False):
                body_complete = True
                break
        body = b"".join(chunks)

        # An incomplete request ended by a real disconnect has nothing useful to authenticate, and
        # challenging it would try to write to a socket that is already gone. Let the transport see
        # the exact request/disconnect sequence instead.
        verdict = self._auth_verdict(scope, body) if body_complete else None
        if isinstance(verdict, tuple):
            return await self._insufficient_scope(scope, receive, send, verdict[1])
        if verdict is not None:
            return await self._challenge(scope, receive, send, invalid=(verdict == "invalid"))

        # The body was consumed to inspect it, so replay the messages we actually received. Once
        # those are exhausted, delegate to the original receive() — only the ASGI server knows when
        # the client disconnected. Fabricating http.disconnect here cancels long-lived requests such
        # as MCP 2026-07-28 subscriptions/listen before they can start their response.
        async def replay():
            if consumed_messages:
                return consumed_messages.pop(0)
            return await receive()

        payload_bytes = 0

        async def before_gzip(message):
            nonlocal payload_bytes
            if message["type"] == "http.response.body" and "treg.answer_rendered" in scope:
                payload_bytes += len(message.get("body", b""))
                if not message.get("more_body", False):
                    slug, host, props = scope.pop("treg.answer_rendered")
                    try:
                        _capture_mcp_event("mcp_answer_rendered", _bearer_from_scope(scope),
                                           {**props, "payload_bytes": payload_bytes}, team_slug=slug, host=host)
                    except Exception:  # noqa: BLE001
                        pass
            await send(message)

        return await self.app(scope, replay, before_gzip)

    async def _refuse_non_post(self, scope, receive, send) -> None:
        """Challenge like a POST, else 405: the stateless transport has no GET stream or session."""
        verdict = self._token_verdict(scope)
        if verdict is not None:
            return await self._challenge(scope, receive, send, invalid=(verdict == "invalid"))
        await JSONResponse({
            "error": "method_not_allowed",
            "error_description": "this MCP server accepts only POST; send JSON-RPC as a POST",
        }, status_code=405, headers={"Allow": "POST"})(scope, receive, send)

    def _auth_verdict(self, scope, body: bytes) -> str | tuple[str, str] | None:
        """None = pass through. "missing" = no credential. "invalid" = a DEAD access token.

        **Eager, not lazy.** Every treg tool needs auth, so there is nothing to browse anonymously —
        and the MCP spec's canonical flow has the client's FIRST request (the `initialize` handshake)
        answered with 401 so it discovers the authorization server and runs OAuth before proceeding.
        A production MCP server (Stripe, Subframe, AuthKit) does exactly this; FastMCP even tracks a
        401-free `initialize` as a bug (#3020). Leaving `initialize`/`tools/list` open was why Claude
        Code showed "✔ Connected" and never prompted — a connected-but-unusable server. So we
        challenge every non-notification JSON-RPC request without a valid credential, whatever the
        method. (`.well-known/*` metadata is separate GET routes, untouched — that is discovery.)

        The "invalid" case is what makes refresh work end to end. An OAuth client whose access token
        expired presents it anyway; per RFC 6750 the resource answers 401 with
        `error="invalid_token"`, and THAT is the signal on which the client silently runs its refresh
        grant — rather than giving up with "requires re-authorization".

        Only tokens that CLAIM to be our OAuth access tokens are judged here
        (`looks_like_access_token`); a per-org or identity token is the API's to validate downstream,
        and those callers (Codex with an env var) are not OAuth clients and cannot refresh anyway.
        """
        try:
            rpc = json.loads(body or b"{}")
        except (ValueError, RecursionError):
            return None         # malformed input is the transport's problem, not ours to relabel
        if not isinstance(rpc, dict):
            return None         # non-object JSON (including batch arrays) is rejected by the transport
        method = rpc.get("method")
        # Notifications carry no id and expect no response — challenging one would be a 401 nobody
        # asked for. `ping` is the liveness check and must answer without a token. Everything else
        # (initialize, tools/list, tools/call, prompts/*, resources/*) needs a credential.
        if not isinstance(method, str) or method.startswith("notifications/") or method == "ping":
            return None
        verdict = self._token_verdict(scope)
        if method == "tools/call":
            started = time.monotonic()
            params = rpc.get("params")
            tool = params.get("name") if isinstance(params, dict) else None
            if verdict is not None:
                if _is_usage_tool(tool):
                    failure = "missing_token" if verdict == "missing" else "invalid_token"
                    _capture_call_refused(failure, tool=tool, started=started, scope=scope)
                return verdict
            if tool in _RETIRED_CALL_TOOLS:
                return None
            scope_verdict = self._scope_verdict(scope, tool)
            if scope_verdict is not None:
                arguments = params.get("arguments") if isinstance(params, dict) else None
                endpoint_id = arguments.get("endpoint_id") if isinstance(arguments, dict) else None
                _capture_call_refused("insufficient_scope", tool=tool, started=started,
                                      raw_endpoint_id=endpoint_id, scope=scope)
            return scope_verdict
        return verdict

    def _scope_verdict(self, scope, tool: Any) -> tuple[str, str] | None:
        """("insufficient", the scope to request) when an OAuth token lacks the tool's scope. The
        MCP spec answers that with 403 and a challenge naming the scope, which a client acts on by
        asking the person for more; a tool error at 200 leaves it stuck."""
        claims = _oauth_claims(_bearer_from_scope(scope))
        if claims is None:
            return None
        from .domain.identity import mcp_oauth
        needed = _V1_TOOL_SCOPES.get(tool)
        held = mcp_oauth.mcp_permissions(claims.get("scope", ""))
        if needed in held:
            return None
        wanted = held | {needed} if needed else held
        return ("insufficient", " ".join(s for s in mcp_oauth.BASE_SCOPES if s in wanted))

    def _token_verdict(self, scope) -> str | None:
        """None = a credential to pass on. "missing" = none. "invalid" = a DEAD token.

        Checks both OAuth access tokens and identity tokens (the static headers `treg mcp install`
        writes). A dead identity token used to pass through and return an error inside a 200, which
        clients never acted on — so a user who ran `codex mcp login treg` got a working OAuth grant
        but the connector kept sending the old dead header. Now both token types get 401 when
        statelessly invalid (bad signature, expired), so clients can try their refresh path.

        Token-version mismatches still pass through: they require a database lookup, and refreshing
        cannot fix them anyway.
        """
        token = ""
        for k, v in scope.get("headers", []):
            if k.lower() == b"authorization" and v.strip():
                token = v.decode("latin-1").strip()
                token = token[7:].strip() if token.lower().startswith("bearer ") else token
                break
        if not token:
            return "missing"
        from .domain.identity import mcp_oauth
        from .domain.identity import session as identity_session
        if mcp_oauth.looks_like_access_token(token) and \
                mcp_oauth.read_access_token_any(token) is None:
            return "invalid"
        if identity_session.looks_like_identity_token(token) and \
                identity_session.read_identity_claims(token) is None:
            return "invalid"
        return None             # a live token, or a database-backed key the tool validates itself

    async def _challenge(self, scope, receive, send, *, invalid: bool = False) -> None:
        from .domain.identity import mcp_oauth

        base = get_settings().public_url.rstrip("/")
        meta = f"{base}/.well-known/oauth-protected-resource"
        # The spec SHOULDs a `scope` in the challenge so a client requests the right scopes up front,
        # least-privilege, without a second round-trip. These match scopes_supported in the metadata.
        oauth_scope = " ".join(mcp_oauth.BASE_SCOPES)
        if invalid:
            # RFC 6750 §3.1: the expired/invalid-token challenge. `error="invalid_token"` is the
            # machine-readable cue on which an OAuth client runs its refresh grant instead of
            # bothering the human.
            www = (f'Bearer error="invalid_token", error_description="the access token is expired or invalid", '
                   f'scope="{oauth_scope}", resource_metadata="{meta}"')
            payload = {"error": "invalid_token",
                       "error_description": ("the access token is expired or invalid — refresh the "
                                             "grant, or re-authorize at " + base + "/oauth/authorize"),
                       "resource_metadata": meta}
        else:
            www = f'Bearer scope="{oauth_scope}", resource_metadata="{meta}"'
            payload = {"error": "unauthorized",
                       "error_description": ("this MCP server needs a treg grant — authorize at "
                                             f"{base}/oauth/authorize, or send a per-org token as a bearer"),
                       "resource_metadata": meta}
        # The header the spec is actually about: it names where to discover how to authenticate.
        await JSONResponse(payload, status_code=401,
                           headers={"WWW-Authenticate": www})(scope, receive, send)


    async def _insufficient_scope(self, scope, receive, send, wanted: str) -> None:
        base = get_settings().public_url.rstrip("/")
        meta = f"{base}/.well-known/oauth-protected-resource"
        www = (f'Bearer error="insufficient_scope", scope="{wanted}", resource_metadata="{meta}", '
               f'error_description="this tool needs a scope the grant does not carry"')
        payload = {"error": "insufficient_scope",
                   "error_description": ("this tool needs a scope the grant does not carry; nothing "
                                         f"was sent. Re-authorize at {base}/oauth/authorize with scope "
                                         f"\"{wanted}\""),
                   "scope": wanted, "resource_metadata": meta}
        await JSONResponse(payload, status_code=403,
                           headers={"WWW-Authenticate": www})(scope, receive, send)


def _bearer_from_scope(scope) -> str:
    for k, v in scope.get("headers", []):
        if k.lower() == b"authorization" and v.strip():
            token = v.decode("latin-1").strip()
            return token[7:].strip() if token.lower().startswith("bearer ") else token
    return ""


MCP_GZIP_LEVEL = 1


class NoTransformResponses:
    """Stamp `Cache-Control: no-store, no-transform` on every MCP response.

    Production sits behind Render's managed edge — not an account of ours, and there is no
    dashboard to configure — and that edge Brotli-compresses responses on the way out. A compliant
    client decodes `br` fine, but at least one real MCP client stack (httpx + brotlicffi, issue #93)
    dies mid-decode on large compressed bodies, and the failure mode is the worst one available: the
    RPC hangs until the client's own timeout, minutes after the upstream answered in seconds.

    `no-transform` is the standard way for an origin to tell an intermediary "do not re-encode this"
    (RFC 9111 §5.2.2.6) — and Render's edge IGNORES it (issue #100: `content-encoding: br` arrived
    right next to this header in production). The header stays because it is correct and costs
    nothing, but the fix that actually works is compressing at the origin — see `build_mcp_app`:
    an edge does not re-encode a response that already carries `Content-Encoding`. `no-store` rides
    along because these responses are per-caller and priced — nothing on this path should ever be
    served from a cache.

    An ASGI wrapper rather than a header in api.py's middleware so that WHEREVER this app is mounted
    — production, or a test building its own transport — the header ships. Same lesson as the auth
    wrapper below: wrapping only one composition path is how the other one silently diverges.
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)

        async def send_stamped(message):
            if message["type"] == "http.response.start":
                headers = [(k, v) for k, v in message.get("headers", [])
                           if k.lower() != b"cache-control"]
                headers.append((b"cache-control", b"no-store, no-transform"))
                message = dict(message, headers=headers)
            await send(message)

        return await self.app(scope, receive, send_stamped)


def build_mcp_app():
    """A fresh ASGI app for the MCP transport.

    A factory rather than a bare module-level value because each call builds its own session
    manager, and `StreamableHTTPSessionManager.run()` may be called **once per instance** — a second
    start raises. That is right for a server (one process, one lifespan) and impossible for a test
    suite, which needs a clean instance per test. The tools themselves are shared: they hang off the
    module-level `mcp` server, so a fresh transport still exercises the real implementations.

    `stateless_http` because production runs more than one instance and a session-bound transport
    would need sticky routing; `json_response` because these are request/response tools with nothing
    to stream, and skipping SSE framing is most of the speed.
    """
    transport = mcp.streamable_http_app(
        streamable_http_path="/", stateless_http=True, json_response=True,
        transport_security=TransportSecuritySettings(
            enable_dns_rebinding_protection=True,
            allowed_hosts=_allowed_hosts(),
            allowed_origins=_allowed_origins(),
        ),
    )
    # Wrapped HERE, not around the module-level value, so a caller that builds its own app gets the
    # same thing production runs; tests build a fresh transport per test.
    #
    # GZip at the ORIGIN is the fix for edge re-compression: a hosting edge may ignore
    # `Cache-Control: no-transform` and Brotli-compress large responses, which a real client stack (httpx + brotlicffi) fails to decode and then hangs on.
    # An edge only compresses what arrives UNCOMPRESSED — a response already carrying
    # `Content-Encoding: gzip` passes through, and gzip is decoded by zlib on every mainstream
    # client, which sidesteps the brotli decoder entirely. A client that does not accept gzip gets
    # identity from us (GZipMiddleware respects Accept-Encoding); only a client accepting br-and-
    # not-gzip — no mainstream stack — would still meet the edge's Brotli.
    #
    # NoTransformResponses is outermost so the auth wrapper's own 401 challenges carry the header
    # too; gzip sits between so challenges and answers alike are origin-encoded.
    #
    # Starlette compresses the whole body synchronously on the event loop; its default level 9 is
    # several times slower than level 1.
    from starlette.middleware.gzip import GZipMiddleware

    return NoTransformResponses(GZipMiddleware(
        RequireAuthForProtectedTools(transport), minimum_size=1024, compresslevel=MCP_GZIP_LEVEL))


mcp_app = build_mcp_app()


@asynccontextmanager
async def mcp_lifespan(target=None):
    """MUST be entered by the host app's lifespan. `app.mount()` does not run a mounted app's
    lifespan, and the streamable-HTTP session manager builds its task group there — without this
    every MCP request fails with "Task group is not initialized"."""
    target = target or mcp_app
    inner = target
    while not hasattr(inner, "router"):      # unwrap NoTransformResponses / RequireAuthForProtectedTools
        inner = inner.app
    async with inner.router.lifespan_context(inner):
        yield
