"""Application orchestration for organization-scoped provider resources."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Protocol
from urllib.parse import urlencode

import httpx
from sqlmodel import select

from ..config import PRIMARY_SLOT, get_settings, platform_setting_name
from ..domain import money, provider_resources
from ..domain.catalog import store as catalog_store
from ..domain.identity.access import Caller
from ..infra import agentline_accounts, computesdk
from ..infra.db import session_maker
from ..infra.upstream.relay import tag_shared_client
from ..models import ProviderResource
from ..timeutil import utcnow_naive
from . import team_accounts
from .call import resource_facts
from .call.access import catalog_endpoint_access
from .call.service import create_call_context, execute_call
from .call.types import (CallFailure, CallInput, CallerSnapshot, ClientInfo, EmptyBody, GatewayFailed,
                         Origin, UpstreamResponse)


_RESOURCE_RESPONSE_MAX = 8 * 1024 * 1024
_FISH_PAGE_SIZE = 100
_FISH_MAX_PAGES = 100
_PAID_REFS_PER_READ = 500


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
    include_ended: bool = False,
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
        if access.get("tier") == "restricted":
            raise ResourceListFailed(403, access["detail"])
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
            include_ended=include_ended,
        )
        paid = await _paid(db, caller.org_id, rows)
    now = utcnow_naive()
    return ResourceList(
        source="platform",
        resources=[provider_resources.view(row, now=now, paid_micro=paid.get(row.id)) for row in rows],
    )


async def _paid(db, org_id: int, rows: list[ProviderResource]) -> dict[int, int]:
    """What the team paid for each resource with a lifetime: the calls that made and extended it.
    From the ledger, which keeps every charge; `callrecord` can shed a row and lets old ones go.
    One with a call that has no charge on record is left out, never understated."""
    calls = {row.id: refs for row in rows if (refs := provider_resources.paying_calls(row))}
    refs = sorted({ref for found in calls.values() for ref in found})
    charged: dict[str, int] = {}
    for start in range(0, len(refs), _PAID_REFS_PER_READ):
        charged |= await money.charged_micro(db, org_id, refs[start:start + _PAID_REFS_PER_READ])
    return {row_id: sum(charged[ref] for ref in found) for row_id, found in calls.items()
            if all(ref in charged for ref in found)}


# Reading a resource's status: what a provider says now about the resources a team made on treg's
# key that lapse, end by themselves or spend a prepaid balance. Each reader takes a key and the
# resource's upstream id: the team's own key where the provider gives each team an account, else the
# key of the treg account the resource was made on, for ids `providerresource` ties to the team. It
# is a management read, not a call, so it is neither billed nor in the team's call history.
_STATUS_READS_MAX = 100  # of one kind of resource
_STATUS_CONCURRENCY = 4


class _StatusReader(Protocol):
    """`client_code` is the team's code on treg's shared account; a read on a team's own account has
    none."""

    def __call__(self, client: httpx.AsyncClient, key: str, upstream_id: str,
                 client_code: computesdk.RawHeaders = (), /) -> Awaitable[provider_resources.Reading]: ...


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


async def _agentline_number(client: httpx.AsyncClient, team_key: str, number_id: str,
                            _client_code: computesdk.RawHeaders = ()) -> provider_resources.Reading:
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


async def _computesdk_sandbox(client: httpx.AsyncClient, key: str, sandbox_id: str,
                              client_code: computesdk.RawHeaders = ()) -> provider_resources.Reading:
    """A sandbox ends when the lifetime the team paid for is over, or when it is destroyed."""
    body = await computesdk.sandbox(client, key, sandbox_id, client_code)
    facts = resource_facts.read("computesdk", "sandbox", sandbox_id, body)
    if facts is None:
        raise computesdk.SandboxReadError(0)
    return provider_resources.Reading(
        ended=facts.expires_at is not None and facts.expires_at <= utcnow_naive(),
        expires_at=facts.expires_at, expires_label="Ends", expires_by_design=True, facts=facts)


_STATUS_READERS: dict[tuple[str, str], _StatusReader] = {
    ("agentline", "number"): _agentline_number,
    ("computesdk", "sandbox"): _computesdk_sandbox,
}
_ON_TREGS_ACCOUNT = frozenset({"computesdk"})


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
        rows = [(row.id, row.provider, row.resource_kind, row.upstream_id, row.key_slot)
                for row in await provider_resources.list_for_org(db, caller.org_id)
                if (row.provider, row.resource_kind) in _STATUS_READERS]
    rows = [row for reader in _STATUS_READERS
            for row in [row for row in rows if row[1:3] == reader][:_STATUS_READS_MAX]]
    keys: dict[str, str | None] = {}
    for provider in sorted({row[1] for row in rows} - _ON_TREGS_ACCOUNT):
        try:
            keys[provider] = await team_accounts.key_for(caller.org_id, provider, None, may_open=False)
        except (CallFailure, GatewayFailed):
            keys[provider] = None
    gate = asyncio.Semaphore(_STATUS_CONCURRENCY)
    now = utcnow_naive()
    learned: dict[int, provider_resources.Facts] = {}

    async def read(resource_id: int, provider: str, kind: str, upstream_id: str,
                   key_slot: str | None) -> dict:
        key = _account_key(provider, key_slot) if provider in _ON_TREGS_ACCOUNT else keys.get(provider)
        if not key:
            return _status_failed(resource_id, "the team's account there could not be read")
        client_code = tag_shared_client(
            (), catalog_store.load().client_headers.get(provider), provider, caller.org_id,
        ) if provider in _ON_TREGS_ACCOUNT else ()
        async with gate:
            try:
                reading = await _STATUS_READERS[(provider, kind)](
                    upstream_client, key, upstream_id, client_code)
            except (agentline_accounts.AccountApiError, computesdk.SandboxReadError) as exc:
                return _status_failed(resource_id, "not found at the provider" if exc.status == 404
                                      else "the provider did not answer")
        if reading.facts is not None:
            learned[resource_id] = reading.facts
        return provider_resources.status_view(resource_id, reading, now)

    statuses = list(await asyncio.gather(*(read(*row) for row in rows)))
    if learned:
        async with session_maker() as db:
            for row in (await db.execute(select(ProviderResource).where(
                    ProviderResource.org_id == caller.org_id, ProviderResource.id.in_(learned),
                    ProviderResource.status == provider_resources.ACTIVE))).scalars().all():
                provider_resources.learn(row, learned[row.id])
            await db.commit()
    return statuses


def _account_key(provider: str, key_slot: str | None) -> str:
    """The key of the treg account a resource was made on; "" once that account is gone."""
    account = None if key_slot in (None, PRIMARY_SLOT) else f"{provider}/{key_slot}"
    return get_settings().platform_credential(platform_setting_name(provider), account)
