"""Application orchestration for organization-scoped provider resources."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from urllib.parse import urlencode

import httpx

from ..domain import provider_resources
from ..domain.identity.access import Caller
from ..infra import agentline_accounts
from ..infra.db import session_maker
from ..timeutil import utcnow_naive
from . import team_accounts
from .call.access import catalog_endpoint_access
from .call.service import create_call_context, execute_call
from .call.types import (CallFailure, CallInput, CallerSnapshot, ClientInfo, EmptyBody, GatewayFailed,
                         Origin, UpstreamResponse)


_RESOURCE_RESPONSE_MAX = 8 * 1024 * 1024
_FISH_PAGE_SIZE = 100
_FISH_MAX_PAGES = 100


@dataclass(frozen=True)
class ResourceList:
    source: str
    resources: list[dict]


class ResourceListFailed(Exception):
    def __init__(self, status_code: int, detail: object) -> None:
        super().__init__(str(detail))
        self.status_code = status_code
        self.detail = detail


def _fish_voice_rows(payload: object) -> list[dict]:
    if isinstance(payload, list):
        rows = payload
    elif isinstance(payload, dict):
        rows = next(
            (payload[key] for key in ("items", "models", "results", "data")
             if isinstance(payload.get(key), list)),
            [],
        )
    else:
        rows = []
    return [{
        "id": row.get("_id") or row.get("id") or row.get("model_id"),
        "provider": "fishaudio",
        "kind": "voice",
        "upstream_id": row.get("_id") or row.get("id") or row.get("model_id"),
        "display_name": row.get("title") or row.get("name") or "Untitled voice",
        "created_by": None,
        "source_call_id": None,
        "status": "active",
        "created_at": row.get("created_at") or row.get("createdAt"),
        "updated_at": row.get("updated_at") or row.get("updatedAt"),
        "deleted_at": None,
    } for row in rows if isinstance(row, dict) and (
        row.get("_id") or row.get("id") or row.get("model_id")
    )]


async def _read_json(response: UpstreamResponse) -> object:
    chunks: list[bytes] = []
    size = 0
    try:
        async for chunk in response.body_stream:
            raw = chunk if isinstance(chunk, bytes) else str(chunk).encode("utf-8", "replace")
            size += len(raw)
            if size > _RESOURCE_RESPONSE_MAX:
                raise ResourceListFailed(502, {
                    "error": "response_buffer_limit",
                    "message": "provider resource response exceeds treg's 8 MiB buffer",
                })
            chunks.append(raw)
    finally:
        await response.close()
    body = b"".join(chunks)
    try:
        payload = json.loads(body) if body else {}
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ResourceListFailed(502, "provider returned an invalid resource list") from exc
    if response.status >= 400:
        detail = payload.get("detail", payload) if isinstance(payload, dict) else payload
        raise ResourceListFailed(response.status, detail)
    return payload


async def _fish_account_voices(
    caller: Caller,
    upstream_client: httpx.AsyncClient,
    *,
    client_ip: str,
    client_name: str,
) -> list[dict]:
    resources: list[dict] = []
    for page_number in range(1, _FISH_MAX_PAGES + 1):
        query_items = (
            ("self", "true"),
            ("page_size", str(_FISH_PAGE_SIZE)),
            ("page_number", str(page_number)),
        )
        call_input = CallInput(
            method="GET",
            raw_rest="fishaudio.voices.list",
            raw_headers=(),
            query_items=query_items,
            raw_query=urlencode(query_items),
            body=EmptyBody(),
            caller=CallerSnapshot.capture(caller),
            origin=Origin(ip=client_ip),
            client=ClientInfo(name=client_name),
        )
        try:
            upstream = await execute_call(create_call_context(call_input), upstream_client)
        except CallFailure as exc:
            raise ResourceListFailed(exc.status_code, exc.detail) from exc
        payload = await _read_json(upstream)
        rows = _fish_voice_rows(payload)
        resources.extend(rows)
        has_more = payload.get("has_more") if isinstance(payload, dict) else None
        if has_more is False or (has_more is None and len(rows) < _FISH_PAGE_SIZE):
            return resources
    raise ResourceListFailed(502, {
        "error": "provider_resource_page_limit",
        "message": "Fish Audio voice listing exceeded treg's 10,000-item safety limit",
    })


async def list_for_caller(
    caller: Caller,
    *,
    provider: str,
    kind: str,
    include_deleted: bool,
    source: str = "auto",
    upstream_client: httpx.AsyncClient,
    client_ip: str = "",
    client_name: str = "",
) -> ResourceList:
    """Use a Fish BYOK account when present; otherwise read the team's durable resources."""
    provider = provider.strip().lower()
    kind = kind.strip().lower()
    if source != "platform" and provider == "fishaudio" and kind == "voice" and not include_deleted:
        async with session_maker() as db:
            access = await catalog_endpoint_access(
                endpoint_id="fishaudio.voices.list",
                authorization_method="",
                caller=caller,
                db=db,
            )
        if access.get("tier") in ("tool", "credential"):
            resources = await _fish_account_voices(
                caller,
                upstream_client,
                client_ip=client_ip,
                client_name=client_name,
            )
            return ResourceList(source="byok", resources=resources)

    async with session_maker() as db:
        rows = await provider_resources.list_for_org(
            db,
            caller.org_id,
            provider=provider,
            resource_kind=kind,
            include_deleted=include_deleted,
        )
    return ResourceList(
        source="platform",
        resources=[provider_resources.view(row) for row in rows],
    )


# Reading a resource's status: what a provider says now about the resources a team made on treg's
# key that lapse or spend a prepaid balance. Each reader takes the team's own key at that provider
# (a team account, never treg's main key) and the resource's upstream id; it is a management read,
# not a call, so it is neither billed nor in the team's call history.
_STATUS_READS_MAX = 100
_STATUS_CONCURRENCY = 4
_StatusReader = Callable[[httpx.AsyncClient, str, str], Awaitable[provider_resources.Reading]]


def _parse_time(raw: object) -> datetime | None:
    if not isinstance(raw, str) or not raw:
        return None
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone(timezone.utc).replace(tzinfo=None)
    return parsed


def _usd(raw: object) -> Decimal | None:
    if isinstance(raw, bool) or not isinstance(raw, (int, float, str)):
        return None
    try:
        value = Decimal(str(raw))
    except InvalidOperation:
        return None
    return value if value.is_finite() else None


async def _agentline_number(client: httpx.AsyncClient, team_key: str,
                            number_id: str) -> provider_resources.Reading:
    """A number renews by hand: AgentLine releases one not renewed three days after `renews_at`.
    Incoming calls are blocked below one minute of inbound credit."""
    body = await agentline_accounts.number(client, team_key, number_id)
    released = body.get("status") == "released" or bool(body.get("released_at"))
    return provider_resources.Reading(
        name=body.get("phone_number") if isinstance(body.get("phone_number"), str) else "",
        ended=released,
        expires_at=(_parse_time(body.get("released_at")) or utcnow_naive() if released
                    else _parse_time(body.get("renews_at"))),
        expires_label="Renews",
        expires_warn_days=7,
        expired_text=("Released" if released
                      else "Renewal overdue: released three days after its renewal date"),
        balance=None if released else _usd(body.get("inbound_remaining_usd")),
        balance_total=_usd(body.get("inbound_cap_usd")),
        currency="USD",
        balance_label="Inbound credit",
        balance_low_below=Decimal("1.00"),
        balance_empty_below=_usd(body.get("call_rate_per_minute")) or Decimal("0.12"),
        balance_empty_text="used up, incoming calls are blocked",
    )


_STATUS_READERS: dict[tuple[str, str], _StatusReader] = {
    ("agentline", "number"): _agentline_number,
}


def status_reader(provider: str, kind: str) -> _StatusReader | None:
    """The live reader of one kind of resource at a provider, if it reports a status."""
    return _STATUS_READERS.get((provider, kind))


def _status_failed(resource_id: int, why: str) -> dict:
    return {"id": resource_id, "error": why}


async def statuses_for_caller(caller: Caller, *, upstream_client: httpx.AsyncClient) -> list[dict]:
    """The live status of each of the team's active resources a provider can report one for. The
    rows are read in one short session; the team's keys are opened and the provider read with no
    session open. A read that fails reports its own row's error, never the others'."""
    async with session_maker() as db:
        rows = [(row.id, row.provider, row.resource_kind, row.upstream_id)
                for row in await provider_resources.list_for_org(db, caller.org_id)
                if (row.provider, row.resource_kind) in _STATUS_READERS]
    rows = rows[:_STATUS_READS_MAX]
    keys: dict[str, str | None] = {}
    for provider in sorted({provider for _, provider, _, _ in rows}):
        try:
            keys[provider] = await team_accounts.key_for(caller.org_id, provider, None, may_open=False)
        except (CallFailure, GatewayFailed):
            keys[provider] = None
    gate = asyncio.Semaphore(_STATUS_CONCURRENCY)
    now = utcnow_naive()

    async def read(resource_id: int, provider: str, kind: str, upstream_id: str) -> dict:
        key = keys.get(provider)
        if not key:
            return _status_failed(resource_id, "the team's account there could not be read")
        async with gate:
            try:
                reading = await _STATUS_READERS[(provider, kind)](upstream_client, key, upstream_id)
            except agentline_accounts.AccountApiError as exc:
                return _status_failed(resource_id, "not found at the provider" if exc.status == 404
                                      else "the provider did not answer")
        return provider_resources.status_view(resource_id, reading, now)

    return list(await asyncio.gather(*(read(*row) for row in rows)))
