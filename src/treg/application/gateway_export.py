"""What a call gateway is told: the teams it runs, their keys, credit and own credentials, the people opt-out
list and how routed tools order providers (docs/context/architecture/gateway.md).

`current` reads all of it in one short transaction and raises the version when its digest changed, so nothing
that changes a team has to announce it. Credentials are opened and locked under the gateway's key after that,
and only for a gateway that does not have the version.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import uuid
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from .. import oauth_providers
from ..config import get_settings
from ..domain import gateway
from ..domain import suppression as opt_outs
from ..domain.catalog import store as catalog_store
from ..domain.connections.team_secrets import select_team_secrets
from ..domain.governance.budgets import member_daily_spend_cap
from ..domain.identity import api_keys
from ..domain.identity.access import sso_team_allowed
from ..domain.identity.emails import is_closed_visitor_email
from ..domain.team_accounts import ACTIVE as ACCOUNT_ACTIVE
from ..infra import credential_cipher
from ..infra.db import admin_session_maker
from ..models import (
    ApiKey,
    CapabilityPin,
    DenyRule,
    EndUser,
    GatewayTeam,
    Membership,
    Org,
    PeopleSuppression,
    Secret,
    TagBudget,
    TeamAccount,
    Tool,
    User,
)
from .call import resolve, route, route_rules, segment_lookup

COMPANIES = "company_domain"
_MAIN = "secret"
_MOST_CREDENTIAL = 64 * 1024
_OPEN_AT_ONCE = 8
# A gateway gives up after 20 seconds. Nothing goes on for one that has left.
_PATIENCE_S = 15
_one_at_a_time = asyncio.Lock()


class ExportError(RuntimeError):
    """The export cannot be made, so gateways go on with what they have."""


@dataclass
class Content:
    """All that a version stands for. A credential is still sealed here, under the team it is stored for."""

    accounts: list[dict] = field(default_factory=list)
    keys: list[dict] = field(default_factory=list)
    credentials: list[tuple[str, str, int, dict[str, str]]] = field(default_factory=list)
    grants: list[dict] = field(default_factory=list)
    opt_outs: dict = field(default_factory=dict)
    routing: dict = field(default_factory=dict)

    def digest(self) -> str:
        return hashlib.sha256(json.dumps(vars(self), sort_keys=True).encode()).hexdigest()


async def current(have: int) -> dict[str, Any] | None:
    """The export, or None for a gateway that has it. One at a time in a process: they wait for one row anyway."""
    try:
        async with asyncio.timeout(_PATIENCE_S), _one_at_a_time:
            return await _current(have)
    except TimeoutError:
        raise ExportError("the export took too long") from None
    except credential_cipher.CredentialCipherError as exc:
        raise ExportError(str(exc)) from None


async def _current(have: int) -> dict[str, Any] | None:
    rules, table = await route_rules.published(), await segment_lookup.published(COMPANIES)
    async with admin_session_maker() as db:
        row = await gateway.locked_version(db)
        content = await _read(db, gateway.note_routing(row, rules, table))
        version = gateway.note_content(row, content.digest())
        unopened = row.unopened
        await db.commit()
    if version == have:
        waiting = [c for c in content.credentials if [c[0], c[1]] in unopened]
        if not any(await _open_all(waiting)):
            return None
        async with admin_session_maker() as db:
            await gateway.start_new_version(db)
            await db.commit()
        return await _current(have)
    lock = _lock()
    credentials, broken = [], {}
    for (account, provider, _, _), plain in zip(content.credentials, await _open_all(content.credentials), strict=True):
        if plain is None:
            broken[account, provider] = _unsendable(provider)
        else:
            credentials.append({"account": account, "provider": provider,
                                "locked": lock(f"treg-gateway credential {account} {provider}", plain)})
    if broken:
        async with admin_session_maker() as db:
            await gateway.note_unopened(db, version, [list(owner) for owner in broken])
            await db.commit()
    why = {account: reason for (account, _), reason in broken.items()}
    accounts = [{**account, "closed": account["closed"] or why.get(account["id"], "")} for account in content.accounts]
    return {**vars(content), "version": version, "accounts": accounts, "credentials": credentials,
            "routing": {**content.routing, "measured": await _measured()}}


async def _open_all(credentials: list[tuple]) -> list[str | None]:
    opening = asyncio.Semaphore(_OPEN_AT_ONCE)
    try:
        async with asyncio.TaskGroup() as group:
            tasks = [group.create_task(_open(opening, org_id, sealed)) for _, _, org_id, sealed in credentials]
    except ExceptionGroup as failed:
        raise failed.exceptions[0] from None
    return [task.result() for task in tasks]


async def _open(opening: asyncio.Semaphore, org_id: int, sealed: dict[str, str]) -> str | None:
    """The credential in the form a gateway keeps, or None when it cannot be used: one team's must not hold up the
    export for all."""
    async with opening:
        parts = {name: await credential_cipher.unseal_or_none(value, org_id=org_id) for name, value in sealed.items()}
    if not all(parts.values()) or sum(map(len, parts.values())) > _MOST_CREDENTIAL:
        return None
    return parts[_MAIN] if parts.keys() == {_MAIN} else json.dumps(parts)


def _unsendable(provider: str) -> str:
    return f"the team's own credential for {provider} cannot be used on this gateway"


async def companies(sha: str) -> bytes | None:
    return await segment_lookup.published_body(COMPANIES, sha)


def _lock():
    """Lock a text for the gateway: HPKE in base mode, the encapsulated key first."""
    from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PublicKey
    from cryptography.hazmat.primitives.hpke import AEAD, KDF, KEM, Suite

    try:
        key = X25519PublicKey.from_public_bytes(base64.b64decode(get_settings().gateway_public_key, validate=True))
    except ValueError:
        raise ExportError("TREG_GATEWAY_PUBLIC_KEY is not an X25519 public key in base64") from None
    suite = Suite(KEM.X25519, KDF.HKDF_SHA256, AEAD.AES_256_GCM)
    return lambda info, text: base64.b64encode(suite.encrypt(text.encode(), key, info=info.encode())).decode()


async def _read(db: AsyncSession, routing: dict) -> Content:
    content = Content(opt_outs=await _opt_outs(db), routing=routing)
    for row in await gateway.teams(db):
        org = await db.get(Org, row.org_id)
        credentials, unsendable = await _credentials(db, row)
        closed = _why_closed(org, row) or unsendable or await _limit_of_team(db, org)
        content.accounts.append({"id": row.account, "name": org.slug, "closed": closed})
        content.credentials += credentials
        content.keys += await _keys(db, org, row)
        content.grants += [{"id": id_, "account": row.account, "amount_micro": micro, "note": note}
                           for id_, micro, note in await gateway.grants(db, row)]
    return content


def _why_closed(org: Org, row: GatewayTeam) -> str:
    if org.suspended:
        return "the team is suspended"
    return "" if row.moved_at else "the team is being moved to this gateway; try again in a few minutes"


async def _limit_of_team(db: AsyncSession, org: Org) -> str:
    """A limit that the gateway cannot keep, or "". Calls that ignore it would be worse than none."""
    capped = or_(TagBudget.daily_cap_micro.is_not(None), TagBudget.monthly_cap_micro.is_not(None),
                 TagBudget.calls_per_day >= 0, TagBudget.status == "blocked")
    limits = {
        "a daily spending limit": org.daily_cap_micro > 0,
        "a daily limit for its end users": org.end_user_daily_cap_micro is not None
        or org.end_user_calls_per_day is not None or await _any(db, select(EndUser.id).where(
            EndUser.org_id == org.id, or_(EndUser.daily_cap_micro.is_not(None), EndUser.calls_per_day.is_not(None)))),
        "a budget on a tag": await _any(db, select(TagBudget.id).where(TagBudget.org_id == org.id, capped)),
        "a provider chosen for a job": await _any(db, select(CapabilityPin.id).where(CapabilityPin.org_id == org.id)),
        "a rule that blocks calls": await _any(
            db, select(DenyRule.id).where(DenyRule.org_id == org.id, DenyRule.user_id.is_(None))),
    }
    return next((f"the team has {limit}, which this gateway cannot keep" for limit, is_set in limits.items() if is_set), "")


async def _any(db: AsyncSession, query) -> bool:
    return await db.scalar(query.limit(1)) is not None


async def _keys(db: AsyncSession, org: Org, row: GatewayTeam) -> list[dict]:
    """The team's keys that are stored as a hash. A default key is a signed identity, which only treg can read."""
    found = (await db.execute(
        select(ApiKey, Membership, User).join(Membership, ApiKey.membership_id == Membership.id)
        .join(User, Membership.user_id == User.id)
        .where(ApiKey.org_id == org.id, ApiKey.key_hash.is_not(None), ApiKey.state == api_keys.ACTIVE)
        .order_by(ApiKey.id))).all()
    ruled = set((await db.scalars(select(DenyRule.user_id).where(DenyRule.org_id == org.id))).all())
    keys = []
    for key, member, user in found:
        if user.suspended or is_closed_visitor_email(user.email) or not await sso_team_allowed(db, member, key.sso_org_id):
            continue
        limits = {
            "a list of allowed tools": member.tool_access is not None or member.project_access is not None,
            "tags that every call must carry": bool(member.pinned_tags),
            "a daily limit": member.daily_call_cap >= 0 or member_daily_spend_cap(member, org) is not None,
            "a rule that blocks calls": member.user_id in ruled,
        }
        limit = next((limit for limit, is_set in limits.items() if is_set), "")
        keys.append({"id": str(uuid.uuid5(uuid.UUID(row.account), f"key {key.id}")), "account": row.account,
                     "sha256": key.key_hash,
                     "closed": limit and f"this key has {limit}, which this gateway cannot keep"})
    return keys


async def _credentials(db: AsyncSession, row: GatewayTeam) -> tuple[list[tuple], str]:
    """The team's own credentials for catalog providers and the accounts treg opened for it, and why the team
    must be closed when one of its own cannot be sent: treg's key would then serve and charge its calls."""
    secrets = list((await db.scalars(
        select_team_secrets().where(Secret.org_id == row.org_id).order_by(Secret.id.desc()))).all())
    tools = (await db.scalars(select(Tool).where(Tool.org_id == row.org_id))).all()
    bound_at = defaultdict(set)
    for tool in tools:
        # A tool without a secret takes what its caller sends, which cannot be told from here either.
        bound_at[tool.host] |= {b["secret_id"] for b in tool.bindings or [] if b.get("secret_id") is not None} or {None}
    found, unsendable = [], ""
    tools_of = defaultdict(list)
    for entry in catalog_store.load().by_id.values():
        tools_of[entry["provider"]].append(entry)
    for service, entries in sorted(tools_of.items()):
        provider = oauth_providers.get(service)
        if provider is None or provider.auth_kind in ("oauth", "public"):
            continue  # an OAuth connection is asked for one token at a time
        parts = _own_parts(service, provider, secrets)
        used = set().union(*(bound_at.get(host, set()) for host in _hosts(provider, entries)))
        if parts is None or used - {secret.id for secret in parts.values()}:
            unsendable = _unsendable(service)
        elif parts:
            found.append((row.account, service, row.org_id, {name: secret.value for name, secret in parts.items()}))
    opened = await db.scalars(select(TeamAccount).where(
        TeamAccount.org_id == row.org_id, TeamAccount.status == ACCOUNT_ACTIVE).order_by(TeamAccount.provider))
    found += [(row.account, f"{account.provider}/team", row.org_id, {_MAIN: account.sealed_key}) for account in opened]
    return found, unsendable


def _own_parts(service: str, provider, secrets: list[Secret]) -> dict[str, Secret] | None:
    """The secrets that make up the team's credential, newest first as a call picks them: {} without one, None when
    it is not whole or of a kind that only treg can inject."""
    main = (next((s for s in secrets if s.provider == service), None)
            or next((s for s in secrets if s.name == service), None))
    if main is None:
        return {}
    parts = {_MAIN: main}
    if provider.needs_extra_credential:
        extra = next((s for s in secrets if s.name == f"{service}-{provider.extra_credential_name}"), None)
        if extra is None:
            return None
        parts[provider.extra_credential_label.lower().replace(" ", "_")] = extra
    return parts if all(s.kind == "env" for s in parts.values()) else None


def _hosts(provider, entries: list[dict]) -> set[str]:
    """Every host where a call looks for a tool of the team's own, which it prefers to treg's key."""
    bases = set()
    for host in {entry.get("host") for entry in entries}:
        profile = resolve.catalog_profile({"id": host, "provider": provider.service, "host": host}, provider)
        bases.update(profile.tool_lookup_urls(profile.base_url.rstrip("/") + "/"))
    return {urlsplit(base).netloc.lower() for base in bases}


async def _opt_outs(db: AsyncSession) -> dict:
    rows = (await db.execute(select(
        PeopleSuppression.kind, PeopleSuppression.digest, PeopleSuppression.extra_digests))).all()
    stored = next((proof for kind, _, proof in rows if kind == opt_outs.KEYCHECK_KIND), None)
    people = [row for row in rows if row[0] != opt_outs.KEYCHECK_KIND]
    key = get_settings().suppression_key.encode() or None
    state, blocks = opt_outs.key_check_state(stored, key, bool(people))
    if blocks or key is None:
        raise ExportError(f"the people opt-out list cannot be read with TREG_SUPPRESSION_KEY: {state}")
    digests = {digest for _, first, more in people for digest in (first, *more.split())}
    return {"proof": opt_outs.keycheck_digest(key), "digests": sorted(digests)}


async def _measured() -> dict[str, dict]:
    """What past calls say of each tool. It only orders providers and moves all the time, so it is no part of the
    version: a gateway gets it with whatever changes next."""
    wanted = ("hit_rate", "ok_rate", "p50_ms", "p95_ms", "last_ok_days")
    seen = await route.observed_stats(list(catalog_store.load().by_id))
    return {tool: {name: facts[name] for name in wanted} for tool, facts in seen.items() if facts["samples"]}
