"""Target resolution and marketplace pricing for proxied calls."""

from __future__ import annotations

import hashlib
import json
import logging
import math
import re
from email import policy
from email.parser import BytesParser
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass, field
from typing import NamedTuple
from urllib.parse import parse_qsl, urlsplit

from sqlalchemy import and_, case, or_
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

from ... import oauth, oauth_providers
from ... import policy as extension_policy
from ...config import get_settings
from ...domain.capacity import marks as capacity_marks
from ...domain.catalog import params as catalog_params
from ...domain.capacity.routes_view import view as overflow_routes_view
from ...domain.capacity.view import view as capacity_view
from ...domain.catalog import params, schema, store as catalog_store
from ...domain.connections import authorization as connection_authorization
from ...domain.connections import end_users as end_user_rules
from ...domain.connections.refresh import expiry_state
from ...domain.connections.team_secrets import get_team_secret, select_team_secrets
from ...domain.governance import access as access_policy
from ...domain.identity.access import Caller
from ...domain.money import settlement as settlement_basis
from ...domain import plugins, provider_resources
from ...infra.db import session_maker
from ...infra.upstream import pathsegment
from ...domain.governance.access import pinned_tag_predicates
from ...timeutil import utcnow_naive
from ...models import AsyncResourceRecord, AsyncTaskRecord, CallTask, CapabilityPin, EndUser, EndUserJob, Org, Secret, Tool
from ..connect import _host_of, _provider_bindings
from . import cost as call_cost
from . import keyslots
from .types import AuthorizationFailed, ResolutionFailed, ResolvedTarget, TrialPlace

_param_log = logging.getLogger("treg.param_check")


AUTHORIZATION_METHOD_HEADER = "X-Treg-Authorization-Method"
# Public contract: the team's own id for one of its end users. A call naming one uses only that end
# user's connection for an account provider, never the team's own.
END_USER_HEADER = "X-Treg-End-User"


@dataclass(frozen=True)
class QueryValues:
    items: tuple[tuple[str, str], ...]

    def get(self, key: str, default=None):
        return next((value for name, value in reversed(self.items) if name == key), default)

    def multi_items(self) -> list[tuple[str, str]]:
        return list(self.items)


def _normalize_scheme(rest: str) -> str:
    """A path param collapses `https://` to `https:/`; restore it."""
    for sch in ("https:/", "http:/"):
        if rest.startswith(sch) and not rest.startswith(sch + "/"):
            return sch + "/" + rest[len(sch):]
    return rest


@dataclass
class CatalogCredentials:
    """A team's tool, secret, and capability pin rows, read once for a batch access preview."""

    tools: list[Tool]
    secrets: dict[int, Secret]
    pins: dict[str, str] = field(default_factory=dict)

    @classmethod
    async def load(cls, db: AsyncSession, org_id: int) -> CatalogCredentials:
        tools = (await db.execute(select(Tool).where(Tool.org_id == org_id))).scalars().all()
        secrets = (await db.execute(select_team_secrets().where(Secret.org_id == org_id)
                                    .order_by(Secret.id.desc()))).scalars().all()
        pin_rows = (await db.execute(select(CapabilityPin).where(CapabilityPin.org_id == org_id)
                                     .order_by(CapabilityPin.id))).scalars().all()
        pins: dict[str, str] = {}
        for pin in pin_rows:
            pins.setdefault(pin.capability, pin.provider)
        return cls(list(tools), {secret.id: secret for secret in secrets}, pins)


async def _resolve_call(
    rest: str, caller: Caller, db: AsyncSession, *, credentials: CatalogCredentials | None = None,
) -> ResolvedTarget:
    """Resolve `/call/<rest>` to (tool, full upstream URL), scoped to the caller's org. Shapes:

    - URL-passthrough (agent-facing): rest is the real upstream URL. Resolve the tool by host
      (indexed) + longest base_url prefix — the caller types no treg vocabulary, just the API.
    - Named (CLI/legacy): rest = "<tool-name>/<upstream-path>".

    Both lookups are constrained to `org_id`, so two orgs resolve independently (and may reuse
    a tool name or an upstream host without colliding).

    Passthrough candidates are additionally filtered by the caller's ACL (project scope AND the
    per-tool list) *before* the longest-prefix tiebreak. That ordering matters: a same-host tool the
    caller cannot use must not be able to cause a 409 — or win the tiebreak — for someone who can't
    even see it in `list_tools`. This narrows the candidate set, so it can never grant access: whatever
    resolves still passes the access-policy gate. The named shape needs no filter (it resolves one tool).
    """
    org_id = caller.org_id
    norm = _normalize_scheme(rest)
    if norm.startswith("http://") or norm.startswith("https://"):
        try:
            host = urlsplit(norm).netloc.lower()
        except ValueError as exc:  # malformed passthrough URL (e.g. unbalanced IPv6 brackets) → 400, not 500
            raise ResolutionFailed(
                "invalid_target", status_code=400, detail="malformed upstream URL") from exc
        if credentials is not None:
            on_host = [t for t in credentials.tools if t.host == host]
        else:
            on_host = (await db.execute(
                select(Tool).where(Tool.host == host, Tool.org_id == org_id)
            )).scalars().all()
        candidates = [t for t in on_host if access_policy.tool_usable(caller, t)]  # can't use it → can't 409 on it
        # Match on a path-segment boundary, not a raw string prefix: base `.../v2` must NOT match
        # request `.../v20/...` (that would inject v2's credential onto an unregistered sibling path).
        def _prefix_match(base: str) -> bool:
            b = base.rstrip("/")
            return norm == b or norm.startswith(b + "/")

        matches = [t for t in candidates if _prefix_match(t.base_url)]
        if not matches:
            # Tell "no such tool" and "not yours to use" apart. If the ACL filter above is the ONLY
            # reason nothing matched, this is a 403 like the named shape would give — a 404 here
            # would send an admin hunting for a registration that already exists. The message names
            # the HOST the caller already typed, never the internal tool name the ACL hides.
            if any(_prefix_match(t.base_url) for t in on_host):
                raise ResolutionFailed(
                    "tool_access_denied", status_code=403, detail=(
                        f"you don't have access to the registered tool for {host!r} in this team — an "
                        "admin can grant it (dashboard → Team, or `treg org access <you> …`)"))
            raise ResolutionFailed(
                "target_not_found", status_code=404,
                detail=f"no registered tool for upstream {host!r}")
        # Tiebreak on the NORMALIZED length so `.../v1` and `.../v1/` count equal (a real 409), not
        # one silently "longer" than the other.
        longest = max(len(t.base_url.rstrip("/")) for t in matches)
        top = [t for t in matches if len(t.base_url.rstrip("/")) == longest]
        if len(top) > 1:
            # A hand-registered tool for the same API (often predating the OAuth registry, and
            # frequently holding a stale credential) collides on host with the one connect
            # auto-provisioned. Both are real tools, so neither base_url is "longer" — but they are
            # not equally intended: the registry-provisioned one is the live connection the user
            # just authorised, and URL-passthrough is the AGENT-facing mode, so 409-ing here breaks
            # exactly the callers who never typed a tool name. Prefer the provider-backed tool.
            provider_owned = []
            for t in top:
                sids = {b.get("secret_id") for b in (t.bindings or []) if b.get("secret_id") is not None}
                for sid in sids:
                    s = credentials.secrets.get(sid) if credentials is not None else await get_team_secret(db, sid)
                    if s is not None and s.org_id == org_id and s.provider:
                        provider_owned.append(t)
                        break
            if len(provider_owned) == 1:
                return ResolvedTarget(provider_owned[0], norm)
            names = ", ".join(repr(t.name) for t in sorted(top, key=lambda t: t.name))
            raise ResolutionFailed(
                "target_ambiguous", status_code=409, detail=(
                    f"ambiguous: multiple tools match {host!r}: {names}; call one by name as "
                    "/call/<name>/<path>"))
        return ResolvedTarget(top[0], norm)

    name, _, path = rest.partition("/")
    tool = (
        await db.execute(select(Tool).where(Tool.name == name, Tool.org_id == org_id))
    ).scalar_one_or_none()
    if tool is None:
        cat = catalog_store.load()
        # An EXACT catalog id followed by a URL path (`reapi.tasks.get/tasks/<id>`) is the own-tool
        # shape applied to the catalog half: the caller had the right id and wrote the vendor's path
        # by hand. "no tool in this org" sends them hunting in the wrong half of treg; name the
        # endpoint's real parameter slots instead so the next call is the right one.
        if path and (ep := cat.by_id.get(name)) is not None:
            inp = ep.get("input") or {}
            slots = sorted({k for sec in ("pathParams", "queryParams", "query", "body")
                            for k in (inp.get(sec) or {})})
            raise ResolutionFailed(
                "invalid_target", status_code=400, detail={
                    "error": f"{name!r} is a catalog endpoint and takes no URL path",
                    "hint": (f"pass parameters as --query K=V (path and query params) or --data "
                             f"'{{…}}' (body): treg call {name} --query <k>=<v>"
                             + (f"; parameters: {', '.join(slots)}" if slots else "")),
                    "parameters": slots})
        # A DOTTED name that reached here was meant to be a catalog endpoint id and missed — a
        # near-miss id, most often one segment off. Answering "no tool 'lusha.company-signals' in
        # this org" describes the wrong half of treg and leaves the caller nothing to try; naming
        # the real id turns the dead end back into the next call.
        if (name not in cat.by_id and "." in name and not path
                and (near := catalog_store.near_ids(name, cat))):
            raise ResolutionFailed(
                "target_not_found", status_code=404, detail={
                    "error": f"no endpoint {name!r} in the catalog",
                    "hint": "did you mean " + ", ".join(near) + "?",
                    "did_you_mean": near})
        detail = f"no tool {name!r} in this org"
        # A caller may have mistaken a catalog-looking operation for a path on the connected own
        # tool. Look only at callable tools inside this org and only on the error path; the first
        # dotted segment is the provider/tool convention (`google-analytics.report` →
        # `google-analytics`). Connection
        # suffixes also count, so an org whose surviving account is `google-analytics-2` still gets
        # an actionable route. Keep catalog_store.near_ids above provider-local and unchanged.
        own_tools = (await db.execute(
            select(Tool).where(Tool.org_id == org_id)
        )).scalars().all()
        first_segment = name.partition(".")[0]
        own_near = sorted({
            t.name for t in own_tools
            if access_policy.tool_usable(caller, t) and (
                name.startswith(t.name + ".")
                or t.name == first_segment
                or t.name.startswith(first_segment + "-")
            )
        }, key=lambda candidate: (-len(candidate), candidate))
        if own_near:
            suggested = own_near[0]
            raise ResolutionFailed(
                "target_not_found", status_code=404, detail={
                    "error": detail,
                    "hint": (f"your org has tool {suggested!r} — call "
                             f"/call/{suggested}/<path>"),
                    "did_you_mean": own_near,
                }, own_tool_names=frozenset(t.name for t in own_tools))
        # A bare provider name (`treg call tikhub /path`) stays a miss, but points at the
        # marketplace form instead of dead-ending — its endpoints are callable without a tool.
        if oauth_providers.get(name) is not None or name in cat.provider_meta:
            detail += (f" — but {name!r} is a marketplace provider; call its endpoints directly: "
                       f"treg catalog search <what you need> → treg call <endpoint-id>")
        raise ResolutionFailed("target_not_found", status_code=404, detail=detail,
                               own_tool_names=frozenset(t.name for t in own_tools))
    base = tool.base_url.rstrip("/")
    # No path → the base URL itself, WITHOUT a trailing slash: a base pinned to a full resource
    # (e.g. .../v1/charges) must relay as-is — Stripe 404s `/v1/charges/`.
    return ResolvedTarget(tool, (f"{base}/{path.lstrip('/')}" if path else base))


async def resolve_call_target(
    rest: str,
    caller: Caller,
    resolver: Callable[[str, Caller, AsyncSession], Awaitable[ResolvedTarget]],
) -> ResolvedTarget:
    async with session_maker() as db:
        return await resolver(rest, caller, db)


def _catalog_endpoint_for(rest: str) -> dict | None:
    """The catalog endpoint `rest` names, or None. Only a dotted, slash-free rest can be an
    endpoint id, so tool names and URL/named shapes never reach the catalog lookup."""
    if "/" in rest or "." not in rest or rest.startswith("http"):
        return None
    return catalog_store.load().by_id.get(rest)


def vendor_path_endpoint(
    rest: str, method: str, query: QueryValues,
) -> tuple[dict, tuple[tuple[str, str], ...]] | None:
    """`<provider>/<path>` -> (catalog row, its path parameters), or None when the first segment is
    not a catalog provider. `path` is relative to the provider's base URL, so the same URL means
    the same upstream request whether it reaches a team's own tool named `<provider>` (which wins,
    in `_resolve_call`) or this catalog lookup. Matched rows run exactly as `/call/<id>`, with
    each `{param}` given as the query parameter of that name.

    A literal segment beats a `{param}` (fewer placeholders win, as the vendor routes `/users/me`
    before `/users/{id}`); rows still tied are refused, never guessed. Rows on another host than
    the provider's base URL, rows whose path varies by authorization method, and rows whose path
    carries a fixed query are reachable by id only. No match is a 404: nothing is relayed."""
    service, sep, path = rest.partition("/")
    if not sep or rest.startswith("http"):
        return None
    cat = catalog_store.load()
    rows = [ep for ep in cat.by_id.values() if ep.get("provider") == service]
    provider = oauth_providers.get(service)
    if not rows or provider is None or not provider.base_url:
        return None
    base_host = _host_of(provider.base_url)
    wanted = ("/" + path).split("/")
    # ponytail: linear scan of one provider's rows, only on the vendor-path fallthrough.
    matched: list[tuple[dict, tuple[tuple[str, str], ...]]] = []
    for ep in rows:
        template = ep.get("path") or "/"
        if (ep.get("kind") == "routed" or "?" in template or ep.get("authorization_paths")
                or (ep.get("host") and str(ep["host"]).strip().lower() != base_host)):
            continue
        parts = ("/" + template.lstrip("/")).split("/")
        if len(parts) != len(wanted):
            continue
        params = []
        for want, part in zip(wanted, parts):
            if (name := re.fullmatch(r"\{(\w+)\}", part)) and want:
                params.append((name.group(1), want))
            elif want != part:
                break
        else:
            matched.append((ep, tuple(params)))
    target = f"{provider.base_url.rstrip('/')}/{path}"
    same_method = [m for m in matched if (m[0].get("method") or "GET").upper() == method.upper()]
    if not same_method:
        if matched:
            methods = sorted({(m[0].get("method") or "GET").upper() for m in matched})
            raise ResolutionFailed(
                "method_mismatch", status_code=400,
                detail=f"{target} is {' or '.join(methods)} in the catalog, not {method.upper()}")
        base_path = urlsplit(provider.base_url).path.rstrip("/")
        hint = (f"paths are relative to {provider.base_url}: drop the leading {base_path!r}"
                if base_path and ("/" + path).startswith(base_path + "/") else
                f"{service!r} is a catalog provider and paths are relative to {provider.base_url}; "
                "treg catalog search <what you need> → treg call <endpoint-id>")
        raise ResolutionFailed("target_not_found", status_code=404, detail={
            "error": f"no catalog endpoint for {method.upper()} {target}", "hint": hint})
    fewest = min(len(params) for _, params in same_method)
    top = [m for m in same_method if len(m[1]) == fewest]
    if len(top) > 1:
        ids = sorted(ep["id"] for ep, _ in top)
        raise ResolutionFailed("target_ambiguous", status_code=409, detail={
            "error": f"{method.upper()} {target} matches several catalog endpoints",
            "hint": "call one by id: /call/<endpoint-id>", "candidates": ids})
    ep, params = top[0]
    if clash := [name for name, _ in params if query.get(name) is not None]:
        raise ResolutionFailed(
            "catalog_parameter_invalid", status_code=400, parameter=f"pathParams.{clash[0]}",
            rule="repeat", detail=f"{clash[0]} is already given by the path")
    return ep, params


def _enforce_catalog_status(ep: dict) -> None:
    """Refuse a catalog id the provider has retired or broken, with its migration story.

    This runs only after `_resolve_call` has failed and `_catalog_endpoint_for` has identified a
    real catalog id. A team's own tool with the same name therefore still wins, and URL-passthrough
    calls never enter this path at all.
    """
    status = str(ep.get("status") or "").strip().lower()
    if not status:
        return
    detail = f"{ep['id']} is {status}"
    if note := str(ep.get("status_note") or "").strip():
        detail += f": {note}"
    if successor := str(ep.get("superseded_by") or "").strip():
        detail += f" Use {successor} instead."
    else:
        if routed := routed_replacement(ep):
            detail += f" Use {routed} instead: it does the same job and picks the provider."
        # Most retirements have no same-provider successor, so `superseded_by` has nothing to say
        # for them. A cross-provider sibling is the only help left.
        if alternatives := _capability_alternatives(ep):
            detail += " " + " ".join(alternatives)
        elif not routed:
            detail += " No replacement is currently catalogued."
    raise ResolutionFailed("catalog_retired", status_code=410, detail=detail)


def _authorization_method(secret: Secret) -> str:
    """Stored grant method, including the provider's declared legacy inference."""
    provider = oauth_providers.get(secret.provider) if secret.provider else None
    return (
        provider.authorization_method_name(secret.authorization_method)
        if provider else secret.authorization_method
    )


async def _marketplace_secret(
    service: str, org_id: int, db: AsyncSession | None, methods: tuple[str, ...] = (),
    *, credentials: CatalogCredentials | None = None,
) -> Secret | None:
    """Tier 2's credential: an org secret tagged with this provider (registry connects), else one
    NAMED exactly for it (`treg secret add tikhub …`). Newest wins — a reconnect supersedes."""
    if methods:
        if credentials is not None:
            tagged_rows = [s for s in credentials.secrets.values() if s.provider == service]
        else:
            tagged_rows = (await db.execute(
                select_team_secrets().where(Secret.org_id == org_id, Secret.provider == service)
                .order_by(Secret.id.desc()))).scalars().all()
        # Rows are newest first. Preserve the first row for each method; assigning every row into
        # a comprehension would let the oldest reconnect overwrite the newest one.
        by_method: dict[str, Secret] = {}
        for row in tagged_rows:
            by_method.setdefault(_authorization_method(row), row)
        for method in methods:
            if method in by_method:
                return by_method[method]
        return None
    if credentials is not None:
        rows = list(credentials.secrets.values())
        return (next((s for s in rows if s.provider == service), None)
                or next((s for s in rows if s.name == service), None))
    return (await db.execute(
        select_team_secrets()
        .where(Secret.org_id == org_id, or_(Secret.provider == service, Secret.name == service))
        .order_by(case((Secret.provider == service, 0), else_=1), Secret.id.desc()).limit(1)
    )).scalars().first()


async def _own_key_providers(
    services: set[str], org_id: int, db: AsyncSession | None,
    *, credentials: CatalogCredentials | None = None,
) -> set[str]:
    """Which of `services` the team holds its own credential for: those `_marketplace_secret` would
    find one for, read with one query."""
    if not services:
        return set()
    if credentials is not None:
        rows = [(s.provider, s.name) for s in credentials.secrets.values()]
    else:
        names = sorted(services)
        rows = (await db.execute(select_team_secrets(Secret.provider, Secret.name).where(
            Secret.org_id == org_id, or_(Secret.provider.in_(names), Secret.name.in_(names)),
        ))).all()
    return {value for row in rows for value in row} & services


class EndUserRef(NamedTuple):
    id: int
    external_id: str
    daily_cap_micro: int | None = None  # effective limits; None = no limit
    calls_per_day: int | None = None


async def resolve_end_user(external_id: str, caller: Caller) -> EndUserRef:
    """The team's end user a call names. A blank id is refused: it must never run the call on the
    team's own account."""
    org_id = caller.org_id
    if not caller.org.end_users_enabled:
        raise AuthorizationFailed("end_users_disabled", status_code=403, detail={
            "error": "end_users_disabled", "message": end_user_rules.DISABLED})
    try:
        access_policy.require_end_user(caller)
    except access_policy.AccessPolicyError as exc:
        raise AuthorizationFailed("tool_access_denied", status_code=403, detail=exc.detail) from None
    try:
        end_user_rules.valid_external_id(external_id)
    except end_user_rules.EndUserRuleError as exc:
        raise ResolutionFailed("end_user_invalid", status_code=422, detail=str(exc)) from None
    async with session_maker() as db:
        found = (await db.execute(select(EndUser.id, EndUser.daily_cap_micro, EndUser.calls_per_day).where(
            EndUser.org_id == org_id, EndUser.external_id == external_id))).first()
    if found is None:
        raise ResolutionFailed("end_user_not_connected", status_code=404, detail={
            "error": "end_user_not_connected", "end_user": external_id,
            "message": (f"end user {external_id!r} has no connections in this team: send them a "
                        "connect link (POST /end-users/{id}/connect)"),
        })
    return EndUserRef(
        found.id, external_id,
        end_user_rules.effective_limit(found.daily_cap_micro, caller.org.end_user_daily_cap_micro),
        end_user_rules.effective_limit(found.calls_per_day, caller.org.end_user_calls_per_day))


def end_user_not_connected(external_id: str, display_name: str) -> ResolutionFailed:
    return ResolutionFailed("end_user_not_connected", status_code=404, detail={
        "error": "end_user_not_connected", "end_user": external_id,
        "message": (f"end user {external_id!r} has not connected {display_name}: send them a "
                    "connect link (POST /end-users/{id}/connect)"),
    })


async def end_user_secret(
    service: str, org_id: int, end_user_id: int, db: AsyncSession, methods: tuple[str, ...] = (),
) -> Secret | None:
    """The end user's connection for this provider: the newest, in the first grant method that has one."""
    rows = (await db.execute(
        select(Secret).where(Secret.org_id == org_id, Secret.end_user_id == end_user_id,
                             Secret.provider == service)
        .order_by(Secret.id.desc())
    )).scalars().all()
    if not methods:
        return rows[0] if rows else None
    by_method: dict[str, Secret] = {}
    for row in rows:
        by_method.setdefault(_authorization_method(row), row)
    return next((by_method[m] for m in methods if m in by_method), None)


@dataclass
class MarketplaceCall:
    """One resolved catalog-endpoint call: where it goes, who paid for the credential, and — when
    treg's own key is paying — what the ledger is holding for it. `call_tool` carries this from
    resolution through the relay to the settle and the telemetry row, so the endpoint id and the
    credential tier are recorded even when the call fails."""

    tool: Tool                      # real (tier 1) or virtual + never persisted (tiers 2/4)
    upstream: str
    consumed: set[str]              # query params eaten by `{placeholder}` path substitution
    endpoint_id: str
    provider: str
    tier: str                       # tool | credential | anonymous | platform | platform-overflow
    cost_type: str = ""             # cost.type — decides whether a 4xx is billable (per_call is)
    estimate_micro: int = 0         # RAW provider estimate; the ledger applies the margin
    worst_case_micro: int = 0       # RAW declared worst case; the hold is never below it
    max_cost_micro: int | None = None  # remaining caller ceiling, inherited by overflow
    params_hash: str = ""
    call_id: str | None = None      # the ledger hold, once reserved (metered calls only)
    payer_org_id: int | None = None  # captured from the trusted caller when reserving
    reserved_micro: int | None = None  # the held amount; None for legacy in-memory callers
    reserved_at: float | None = None  # monotonic time no later than the hold's creation
    # The call rides a REGISTRY OAUTH CONNECT of a provider that bills treg's app per use (X's
    # pay-per-use: the app owner pays whoever's token made the call). Orthogonal to `tier` — the
    # credential is genuinely the org's own (tier 1/2), but the upstream bill is ours, so the call
    # is metered anyway. Set by `_billed_marketplace` after the bound secrets are known.
    billed_oauth: bool = False
    unit_micro: int = 0             # RAW per-resource price for a per_result settle-by-count
    reported_charge_unit_micro: int = 0  # RAW value of one response-reported provider credit
    # treg's own account is marked exhausted AND an overflow route is enabled: skip the direct
    # attempt (no hold, no vendor 402) and go straight to the child cycle.
    skip_direct: bool = False
    settlement_basis: dict = field(default_factory=dict)
    request_data: dict = field(default_factory=dict)
    async_descriptor: dict | None = None
    resource_ownership: dict | None = None
    managed_resource: dict | None = None
    kind: str = ""                  # the row's `kind`; a free `utility` list streams (streamable_free_result)
    echoes_credential: bool = False  # the row's `echoes_credential`: its answers are read whole, never streamed
    public_resource_ids: tuple[str, ...] = ()
    # On an endpoint declaring `spooled_response`: the response paths its settlement reads (the
    # usage meters, the `expect` success rule). A metered 2xx goes to disk; only these are kept.
    spooled_evidence: tuple[str, ...] = ()
    # A platform-key utility poll was authorized against this org-owned submission. The buffered
    # response may teach the same row its provider result/file id before the background worker runs.
    async_owner_call_id: str | None = None
    # The call that started the job this call reads by id (a poll, a result read or download), when
    # its ownership record names it: the people opt-out tells the caller what became of that job.
    job_call_id: str | None = None
    # The row that started that job, read only on a row declaring `result_links`: the people
    # opt-out keeps a job's direct result links only when this is known and not a people row.
    job_endpoint_id: str | None = None
    # Reserved with no hold (`holdless_eligible`, no tag that needs one): settle has nothing to close.
    holdless: bool = False
    # (call_ref, caller tags) of a tagged holdless call: a billable settle writes its $0 tag rows.
    holdless_tags: tuple[str, dict[str, str]] | None = None
    # (org_id, provider, UTC day) of the trial place this call took (`trial.take_place`), until
    # `trial.finish_place` keeps or returns it.
    trial_place: TrialPlace | None = None
    # Reserved from the team's allowance counter of this epoch, not a hold (money.md "Allowance").
    allowance_epoch: int | None = None
    # That reserve marked the call in flight in the shared store (a keyed call): cleared once its
    # charge is written.
    allowance_marked: bool = False
    # The caller's tags of a tagged call that took: carried on its charge, whose fold writes them.
    allowance_tags: dict[str, str] | None = None
    # Its allowance charge was handed to the charge writer, which writes it whatever then happens
    # to the request: a cancel from here on keeps the call's idempotency claim.
    allowance_charged: bool = False
    # The settle decided the provider was paid nothing for this call: no reported cost and no
    # billable amount, whatever the team's balance then covered.
    settled_free: bool = False
    # An overflow child reserve started for this parent: its `{call_ref}:overflow` hold may exist.
    overflow_hold_possible: bool = False
    # Admitted through an active capacity lock as its probe (domain.capacity.marks): a 2xx clears
    # exactly that lock.
    probe_lock_id: str | None = None
    # Which of treg's accounts for the provider serves this platform call (`keyslots`); None until
    # the call path picks one when resolution left the choice open.
    key_slot: str | None = None
    # A routed child: settle into this list instead of the ledger (CallContext.deferred_settles).
    deferred: list | None = None
    # A routed child whose root lets it take from the allowance (CallContext.routed_allowance).
    routed_allowance: bool = False
    # A v2 row's frozen cost terms (`call.cost`): the settle follows the v2 settlement order.
    cost_terms: dict | None = None
    capability_pinned: bool = False
    # A sponsored call (`CallInput.sponsored`): reserved with no hold whatever its price, and its
    # settle keeps what the team would have been charged here (`sponsored_charge_micro`) plus the
    # raw provider cost (`sponsored_cost_micro`, in `estimate_micro` units) instead of charging it.
    sponsored: bool = False
    sponsored_charge_micro: int | None = None
    sponsored_cost_micro: int | None = None

    @property
    def held_micro(self) -> int:
        """What a paid call of this request holds, RAW: its estimate, never below the row's
        declared worst case."""
        return max(self.estimate_micro, self.worst_case_micro)

    @property
    def free_owned_poll(self) -> bool:
        """A free status read authorized against this org's durable submission."""
        return (self.tier == "platform" and self.async_owner_call_id is not None
                and self.cost_type == "free" and self.estimate_micro == 0
                and not self.billed_oauth)

    @property
    def streamable_free_result(self) -> bool:
        """A free answer with no body evidence to settle or learn: an authorized final fetch, or a
        free reference list (`kind: utility`) with no ownership rule, which can outgrow the 8 MiB
        settlement buffer (DataForSEO's US location list). Never on a row marked
        `echoes_credential`: its answer is read whole to be masked."""
        ownership = self.resource_ownership or {}
        required = ownership.get("requires") or {}
        return (self.tier == "platform" and self.cost_type == "free" and not self.echoes_credential
                and self.estimate_micro == 0 and not self.billed_oauth
                and self.async_owner_call_id is None and not self.async_descriptor
                and not ownership.get("produces")
                and (str(required.get("kind", "")).startswith("fetch:")
                     or (self.kind == "utility" and not ownership and not self.managed_resource)))

    @property
    def holdless_eligible(self) -> bool:
        """A $0 platform call whose settlement can write nothing: no hold to take or close."""
        ownership = self.resource_ownership or {}
        return (self.tier == "platform" and self.cost_type == "free"
                and self.estimate_micro == 0 and not self.billed_oauth
                and (self.deferred is None or self.routed_allowance)
                and self.async_owner_call_id is None
                and not self.async_descriptor and not ownership.get("produces")
                and (self.settlement_basis.get("amount") or {}).get("kind") != "usage")

    @property
    def team_account(self) -> str:
        """The provider whose sub-account for this team the call is sent on (team-accounts.md):
        treg's key on a provider with team accounts. Empty on every other call."""
        if self.tier != "platform":
            return ""
        return next((str(b["team_account"]) for b in self.tool.bindings or () if b.get("team_account")), "")

    @property
    def metered(self) -> bool:
        """True when OUR money is at stake: treg's platform key (tier 4), or an org credential that
        rides treg's pay-per-use OAuth app (`billed_oauth`). Tiers 1/2 on a provider that bills the
        account owner stay unmetered; there the org's own account pays. An owned free poll reads
        an existing task without reserving or settling money again."""
        return ((self.tier in ("platform", "platform-overflow") or self.billed_oauth)
                and not self.free_owned_poll)


# A `per_result` price is per ROW, so an estimate needs a row count. The caller's own limit param is
# the best available signal; without one, assume a page. Capped, because `limit=100000` must not be
# able to reserve an org's whole balance for a single call — the settle corrects the estimate either way.
_PLATFORM_PAGE_DEFAULT = 20
_PLATFORM_PAGE_MAX = 100
_LIMIT_PARAMS = ("limit", "count", "depth", "page_size", "per_page", "num", "max_results", "size",
                 "pageSize", "perPage", "numResults", "maxResults",
                 "contactsLimit",  # camelCase: companyenrich, exa, lusha; contactsLimit: lusha buying-group
                 "pastNMonths")  # spyfu domain stats: one row per month


# Units that name an INPUT entity rather than a returned row: the caller pays per thing they asked
# about (an SE Ranking `target`, a Serpstat `domain`, a `keyword`; `call` is the flat case). Providers
# billing this way rarely report a per-call cost, so the reserve IS the charge — a wrong count is a
# wrong bill, not a hold the settle trues up.
_ENTITY_UNITS = frozenset({"target", "domain", "keyword", "call"})
_ENTITY_KEYS = ("targets", "keywords", "domains", "urls", "target", "keyword", "domain", "url")
_ENTITY_MAX = 10_000  # a body cannot reserve more than this many entities' worth in one call


def _doc_entities(doc) -> int:
    """Entities named by one JSON object: a list under an entity key (top level, or inside a
    JSON-RPC `params` — serpstat), else one for a scalar target."""
    if not isinstance(doc, dict):
        return 0
    for scope in (doc, doc.get("params")):
        if not isinstance(scope, dict):
            continue
        for key in _ENTITY_KEYS:
            val = scope.get(key)
            if isinstance(val, list):
                return len(val)
            if isinstance(val, str) and val.strip():
                return 1
    return 0


def _entity_count(query, body: bytes) -> int:
    """How many billable input entities a request names. Query first (repeated keys — `target=a&
    target=b` or `targets[]=` — and comma-separated values both count), then the JSON body (an
    entity array, or one per task object in a DataForSEO-style array). Never below one: a request
    that names no entity still asks about the one its path implies."""
    n = 0
    if query is not None:
        items = query.multi_items() if hasattr(query, "multi_items") else list(query.items())
        for key, val in items:
            if key.rstrip("[]") in _ENTITY_KEYS and val is not None and str(val).strip():
                n += max(1, len([p for p in str(val).split(",") if p.strip()]))
    if n == 0 and body:
        try:
            doc = json.loads(body)
        except (ValueError, UnicodeDecodeError):
            doc = None
        if isinstance(doc, list):
            n = sum(_doc_entities(d) for d in doc) or len(doc)
        else:
            n = _doc_entities(doc)
    return max(1, min(n, _ENTITY_MAX))


def _body_limit(body: bytes) -> int | None:
    """A row-count signal from a JSON body: an explicit limit key first (dataforseo takes
    `[{..., "limit": 3}]`, lusha `{"limit": 1}`), else the ARRAY LENGTH — providers that take a
    list of inputs (brightdata's urls, dataforseo's tasks) bill one result per item, so a 1-item
    body estimating at the 20-row default overstated 20x (seen live: $0.03 shown for a $0.0015
    call). Under-estimating is safe either way — the settle trues up, overruns included."""
    if not body:
        return None
    try:
        doc = json.loads(body)
    except (ValueError, UnicodeDecodeError):
        return None
    items = None
    if isinstance(doc, list) and doc:
        items = len(doc)
        doc = doc[0]
    if not isinstance(doc, dict):
        return items
    for name in _LIMIT_PARAMS:
        val = doc.get(name)
        if isinstance(val, int) and not isinstance(val, bool) and val > 0:
            return val
    for name in ("targets", "keywords", "domains", "urls", "lookups", "emails", "contacts", "companies"):
        val = doc.get(name)  # one row per item: moz targets, dataforseo keywords, companyenrich domains, brightdata urls, lusha contacts/companies
        if isinstance(val, list) and val:
            return len(val)
    # icypeas / lusha: {"pagination": {"size": 10}}; influencersclub: {"paging": {"limit": 10}}.
    for envelope in ("pagination", "paging"):
        nested = doc.get(envelope)
        if isinstance(nested, dict):
            for name in _LIMIT_PARAMS:
                val = nested.get(name)
                if isinstance(val, int) and not isinstance(val, bool) and val > 0:
                    return val
    return items


def _body_text_characters(body: bytes) -> int:
    """Count the provider-facing ``text`` field for character-priced generation calls.

    The catalog price is already normalized to USD per character. Invalid JSON or a missing text
    field reserves one unit rather than zero; platform request validation/provider rejection still
    decides whether the call is relayed or charged.
    """
    if body:
        try:
            document = json.loads(body)
        except (ValueError, UnicodeDecodeError):
            document = None
        if isinstance(document, dict) and isinstance(document.get("text"), str):
            return max(1, len(document["text"]))
    return 1


def _body_text_utf8_bytes(body: bytes) -> int:
    """Count Fish Audio's billed unit: UTF-8 bytes in the JSON ``text`` string."""
    if body:
        try:
            document = json.loads(body)
        except (ValueError, UnicodeDecodeError):
            document = None
        if isinstance(document, dict) and isinstance(document.get("text"), str):
            return max(1, len(document["text"].encode("utf-8")))
    return 1


def team_label(org_id: int) -> str:
    """The calling team's label on a shared provider account: stable, one per team, the same for
    every provider. A row's `team_label` fields must carry it on treg's key (see
    `_enforce_team_label`), so what the provider keeps under a label is one team's alone."""
    return "team-" + hashlib.sha256(f"treg-team:{org_id}".encode()).hexdigest()[:16]


def _request_value(path: str, body: bytes, headers, query) -> list[str]:
    """Every value the request supplies at a dotted catalog path (`body.x`, `headers.x`,
    `queryParams.x`, `pathParams.x`). Path params arrive as query params before substitution."""
    where, name = path.split(".", 1)
    if where == "headers":
        return _request_header_values(headers, name.lower())
    if where in ("queryParams", "pathParams"):
        return [str(v) for k, v in query.multi_items() if k == name] if query is not None else []
    value: object = _json_object(body) if body else {}
    for part in name.split("."):  # body paths may be nested: `notify.email`
        value = value.get(part) if isinstance(value, dict) else None
    return [] if value is None else [value if isinstance(value, str) else json.dumps(value)]


def _enforce_team_label(ep: dict, org_id: int, body: bytes, headers=None, query=None) -> None:
    """On treg's shared key, every `team_label` field must name the caller's own team, exactly
    once. The caller sends it, so the relay stays faithful; a missing or other team's label is a
    400 that names the expected value."""
    expected = team_label(org_id)
    for path in ep.get("team_label") or ():
        if _request_value(path, body, headers, query) != [expected]:
            raise ResolutionFailed(
                "catalog_parameter_invalid", status_code=400, rule="fixed", detail={
                    "error": "catalog_parameter_invalid", "endpoint_id": ep["id"],
                    "parameter": path, "expected": expected,
                    "message": f"{ep['id']} on treg's key requires {path} = {expected}, "
                               "your team's label: send it exactly",
                },
            )


def _enforce_caller_email(ep: dict, email: str, body: bytes, headers=None, query=None) -> None:
    """On treg's shared key, a `caller_email` field the caller sends may only be its own verified
    email, so a shared provider account never sends mail to someone else. Absent is fine; the
    caller sends it, so the relay stays faithful."""
    own = (email or "").strip().lower()
    for path in ep.get("caller_email") or ():
        values = _request_value(path, body, headers, query)
        if values and [str(v).strip().lower() for v in values] != [own]:
            raise ResolutionFailed(
                "catalog_parameter_invalid", status_code=400, rule="fixed", detail={
                    "error": "catalog_parameter_invalid", "endpoint_id": ep["id"],
                    "parameter": path, "expected": email,
                    "message": f"{ep['id']} on treg's key sends {path} only to your own email, "
                               f"{email}; leave it out to get no email",
                },
            )


def _request_quantity(cost: dict, body: bytes, query) -> int | None:
    """The quantity a `cost.quantity` row prices by: a positive integer the caller chose, at most
    the declared maximum. None when absent or not a whole number in range."""
    rule = cost.get("quantity") if isinstance(cost.get("quantity"), dict) else None
    if not rule:
        return None
    values = _request_value(str(rule.get("field")), body, None, query)
    top = int(rule.get("max") or 0)
    # Longer than the maximum's digits is out of range, and checked before int(): Python refuses
    # to convert a very long digit string, which would answer 500 instead of this 400.
    if (len(values) != 1 or not str(values[0]).strip().isdigit()
            or len(str(values[0]).strip()) > len(str(top))):
        return None
    n = int(str(values[0]).strip())
    return n if 1 <= n <= top else None


def _enforce_request_quantity(ep: dict, cost: dict, body: bytes, query) -> None:
    """A row priced by a quantity the caller chooses refuses a missing or out-of-range one before
    anything is held, so the hold and the charge are exactly what the caller asked for."""
    rule = cost.get("quantity") if isinstance(cost.get("quantity"), dict) else None
    if rule and _request_quantity(cost, body, query) is None:
        raise ResolutionFailed(
            "catalog_parameter_invalid", status_code=400, rule="range", detail={
                "error": "catalog_parameter_invalid", "endpoint_id": ep["id"],
                "parameter": rule.get("field"),
                "message": f"{ep['id']} needs {rule.get('field')}: a whole number from 1 to "
                           f"{rule.get('max')}",
            },
        )


def _asked_rows(raw: str, top: int) -> int | None:
    """The row count one request value asks for, from 1 to `top`. `100.0` and `1e2` count as the whole
    number they equal, since a provider may read them so; None when it names no count."""
    raw = raw.strip()
    if raw.isdigit():
        return top if len(raw) > len(str(top)) else max(1, min(int(raw), top))
    try:
        value = float(raw)
    except ValueError:
        return None
    return math.ceil(min(value, top)) if value > 0 else None


def _reserved_rows(cost: dict, body: bytes, query) -> int:
    """Rows a `cost.reserve.rows` price holds: the caller's value (the largest of a repeated one),
    else the declared default, at most the declared max, rounded up to whole `per` blocks."""
    rule = cost["reserve"]["rows"]
    top = int(rule["max"])
    values = _request_value(rule["param"], body, None, query if hasattr(query, "multi_items") else None)
    asked = [n for value in values if (n := _asked_rows(value, top)) is not None]
    n = max(asked, default=int(rule["default"]["value"]))
    per = int(cost.get("per") or 1)
    return -(-n // per) * per


def _platform_estimate_micro(cost: dict, query, body: bytes = b"") -> int:
    """What one call is expected to cost the platform, in RAW micro-USD (no margin — ledger.reserve
    applies that). Rounds UP: a fraction of a micro-dollar is not representable and must not round to
    free. Returns 0 for a genuinely free endpoint, which reserves nothing."""
    usd = cost.get("usd")
    if usd is None:
        return 0
    n = 1
    if isinstance(cost.get("quantity"), dict):
        # A quantity the caller chose (a budget): validated before reserve, so the hold is exact.
        n = _request_quantity(cost, body, query) or 1
    elif cost.get("unit") == "character":
        n = _body_text_characters(body)
    elif cost.get("unit") == "utf8_byte":
        n = _body_text_utf8_bytes(body)
    elif isinstance(cost.get("reserve"), dict):
        n = (_reserved_rows(cost, body, query) if "rows" in cost["reserve"]
             else _entity_count(query, body))
    elif cost.get("type") == "per_result" and cost.get("unit") in _ENTITY_UNITS:
        # Priced per INPUT entity, not per returned row: the page-size default below has no
        # meaning here. The request names how many entities it asks about.
        n = 1 if cost.get("unit") == "call" else _entity_count(query, body)
    elif cost.get("type") == "per_result":
        asked = None
        for name in _LIMIT_PARAMS:
            raw = query.get(name)
            if raw is not None and str(raw).strip().isdigit():
                asked = int(str(raw).strip())
                break
        if asked is None:
            asked = _body_limit(body)  # POST providers put the row count in the body, not the query
        n = max(1, min(asked or _PLATFORM_PAGE_DEFAULT, _PLATFORM_PAGE_MAX))
    # Round to 9 dp BEFORE the ceil: float artifacts (0.0015 × 3 → 4500.000000001) must not
    # over-reserve a phantom micro-dollar.
    raw_micro = round(usd * n * 1_000_000, 9)
    whole = int(raw_micro)
    return whole + 1 if raw_micro > whole else whole


# X bills pay-per-use: the APP OWNER is billed per resource read / per post written,
# whoever's user token made the call. A registry connect rides treg's app, so those calls spend
# treg's prepaid credits and must be metered against the org's balance - the same reserve->settle
# path as tier 4. A BYO connect (/oauth/start with the caller's own client_id) stores
# `secret.provider == ""` and is therefore never flagged: its upstream bill is already the org's.

def _usd_to_micro(usd: float) -> int:
    """USD → RAW micro-USD, rounded UP like `_platform_estimate_micro` — a fraction of a
    micro-dollar must not round to free."""
    raw = round(usd * 1_000_000, 9)
    whole = int(raw)
    return whole + 1 if raw > whole else whole


def _rate_micro(usd: float | None, *, own_key_only: bool) -> int:
    """A catalog rate in RAW micro-USD. A row treg's key never serves prices a rate fx.yaml leaves
    `usd: null` (or lacks) at 0, the informational price of an own-key call; on a platform-eligible
    row a missing rate still raises."""
    if usd is None:
        if own_key_only:
            return 0
        raise ValueError("a platform-eligible catalog row has no USD rate")
    return _usd_to_micro(usd)


def _truthy(value) -> bool:
    """Provider query/body booleans arrive as strings or JSON booleans; interpret both."""
    return value is True or (isinstance(value, str) and value.strip().lower() in ("1", "true", "yes"))


_OCTEN_ENDPOINTS = frozenset({
    "octen.web.search", "octen.web.search.broad", "octen.web.search.news", "octen.web.extract",
})


def _json_object(body: bytes) -> dict:
    try:
        doc = json.loads(body) if body else {}
    except (ValueError, UnicodeDecodeError):
        return {}
    return doc if isinstance(doc, dict) else {}


def _input_count(doc: dict, keys: tuple[str, ...]) -> int:
    """Count request records without mistaking field-selection arrays for billable inputs."""
    sizes = [len(doc[k]) for k in keys if isinstance(doc.get(k), list)]
    return max(sizes, default=1)


def _credit_modifiers(cost: dict, query, doc: dict) -> tuple[bool, float, float, float]:
    """Return (free, reserve add, settle add, add per requested result) from catalog rules.

    The request SHAPE stays provider-aware, but every credit NUMBER stays in the provider YAML.
    A documented but live-unbilled rider can stay in the safety hold with `reserve_only: true`.
    This prevents a rate-card edit from leaving hardcoded arithmetic in the billing path.
    """
    free, added, settled_added, per_result = False, 0.0, 0.0, 0.0
    modifiers = cost.get("modifiers")
    if not isinstance(modifiers, dict):
        return free, added, settled_added, per_result
    for name, rule in modifiers.items():
        if not isinstance(rule, dict):
            continue
        location = rule.get("location", "query")
        if location == "query":
            values = [query.get(name)]
        elif location == "body":
            values = [doc.get(name)]
        elif location == "lookups":
            lookups = doc.get("lookups") if isinstance(doc.get("lookups"), list) else []
            values = [item.get(name) for item in lookups if isinstance(item, dict)]
        else:
            continue
        when = rule.get("when", "truthy")
        matches = (any(value not in (None, "") for value in values)
                   if when == "present" else any(_truthy(value) for value in values))
        if not matches:
            continue
        if rule.get("set_credits") == 0:
            free = True
        if isinstance(rule.get("add_credits"), (int, float)):
            added += float(rule["add_credits"])
            if not rule.get("reserve_only"):
                settled_added += float(rule["add_credits"])
        if isinstance(rule.get("add_credits_per_result"), (int, float)):
            per_result += float(rule["add_credits_per_result"])
    return free, added, settled_added, per_result


def _octen_rates_or_fail(endpoint_id: str, cost: dict | None) -> dict[str, int]:
    from . import octen
    try:
        return octen.rates_micro(endpoint_id, cost or {})
    except ValueError as exc:
        raise ResolutionFailed(
            "catalog_price_invalid", status_code=503, detail={
                "error": "catalog_price_invalid", "endpoint_id": endpoint_id,
                "message": "Octen pricing is unavailable because its catalog rates are invalid",
            },
        ) from exc


def _marketplace_pricing(
    provider: str, endpoint_id: str, cost: dict | None, query, body: bytes
) -> tuple[int, int]:
    """Return (reserve estimate, response-count unit), in raw micro-USD.

    The catalog remains the price source. This helper only models provider rules that one fixed
    scalar cannot express: provider batch shapes and request-dependent modes.
    `unit` is non-zero only when the response must decide the final charge. A v2 row is priced by
    its own `price` and `reserve` (`call.cost`).
    """
    cat = catalog_store.load()
    ep = cat.by_id.get(endpoint_id)
    if ep is not None and schema.is_v2(ep):
        items = query.multi_items() if hasattr(query, "multi_items") else list((query or {}).items())
        hold, unit, _credit, _terms = call_cost.price(
            ep, cat, settlement_basis.request_evidence([(str(k), str(v)) for k, v in items], body))
        return hold, unit
    if provider == "octen" and endpoint_id in _OCTEN_ENDPOINTS:
        from . import octen
        rates = _octen_rates_or_fail(endpoint_id, cost)
        return octen.estimate_micro(endpoint_id, rates, body), 0
    if provider == "enrichlayer" and cost and cost.get("enrichlayer"):
        from . import enrichlayer
        credit = _usd_to_micro(catalog_store.load().credit_rates["enrichlayer"])
        query_values = dict(query.multi_items()) if isinstance(query, QueryValues) else dict(query)
        return enrichlayer.estimate_micro(endpoint_id, cost, query_values, credit)
    if not cost:
        return 0, 0
    if provider == "contactout" and cost.get("contactout"):
        from . import contactout
        request = _json_object(body) if body else dict(query.multi_items())
        return contactout.estimate(cost, request), 0
    if provider == "dropleads":
        doc = _json_object(body)
        rate = float(cost.get("usd") or 0)
        unit = _usd_to_micro(rate)
        if endpoint_id == "dropleads.companies.enrich":
            domains = doc.get("domains") if isinstance(doc.get("domains"), list) else []
            names = doc.get("companyNames") if isinstance(doc.get("companyNames"), list) else []
            # More than 50 is rejected before charging; reserve the maximum valid request.
            return _usd_to_micro(rate * max(1, min(len(domains) + len(names), 50))), unit
        if endpoint_id == "dropleads.companies.search":
            nested = doc.get("pagination") if isinstance(doc.get("pagination"), dict) else {}
            raw = nested.get("limit", 20)
            asked = int(str(raw).strip()) if not isinstance(raw, bool) \
                and str(raw).strip().isdigit() else 20
            asked = max(1, min(asked, 50))
            return _usd_to_micro(rate * asked), unit
    estimate = _platform_estimate_micro(cost, query, body)
    credit_rate = (catalog_store.load().credit_rates.get(provider)
                   if cost.get("currency") == "credit" else None)
    if credit_rate and cost.get("type") == "per_result":
        unit = _usd_to_micro(credit_rate)
    elif cost.get("type") == "per_success" and cost.get("usd"):
        unit = _usd_to_micro(cost["usd"])
    else:
        unit = (_usd_to_micro(cost["usd"])
                if cost.get("type") == "per_result" and cost.get("usd") else 0)
    if provider == "quickenrich":
        credit = _usd_to_micro(float(cost.get("usd") or 0))
        if endpoint_id == "quickenrich.people.search.domain":
            # Fixed 20-row page; title queries charge each contactable employee, otherwise one page.
            return credit * (20 if query.get("title") else 1), credit
        if endpoint_id == "quickenrich.companies.search":
            doc = _json_object(body)
            size = doc.get("per_page", 10)
            size = max(1, min(size, 100)) if type(size) is int else 100
            return size * credit, credit
        return estimate, credit
    if provider == "tomba" and endpoint_id == "tomba.companies.emails.list":
        # Tomba bills requested page slots in blocks of ten, with a ten-slot default.
        # A partial non-empty page still costs the full block; settlement frees empty pages.
        raw = query.get("limit")
        size = int(str(raw)) if raw is not None and str(raw).isdigit() else 10
        credit = _usd_to_micro(float(cost.get("usd") or 0))
        return max(1, (size + 9) // 10) * credit, credit
    if provider == "crustdata" and endpoint_id in (
        "crustdata.companies.enrich", "crustdata.people.enrich"
    ):
        doc = _json_object(body)
        count = _input_count(doc, (
            "domains", "names", "professional_network_profile_urls", "business_emails"
        ))
        return _usd_to_micro(float(cost.get("usd") or 0) * count), unit
    if endpoint_id == "fiber-ai.people.search.natural_language" and credit_rate:
        # Fiber charges 2 NL-interpretation credits on the first page only.
        token = _json_object(body).get("pageToken")
        if not (isinstance(token, str) and token.strip()):
            estimate += _usd_to_micro(2 * credit_rate)
        return estimate, unit
    if provider != "aviato" and not cost.get("modifiers"):
        return estimate, unit

    # Credit-priced providers with a `cost.modifiers` block (Aviato, cloro): the request decides
    # the price, so the reserve is base + every triggered rider, converted at the provider's rate.
    rate = credit_rate
    if not rate:
        return estimate, unit
    def credit_micro(credits):
        return _usd_to_micro(float(credits) * rate)

    doc = _json_object(body)
    free, added, settled_added, per_result = _credit_modifiers(cost, query, doc)
    if free:
        return 0, 0
    credits = float(cost.get("value") or 0) + added
    settled_credits = float(cost.get("value") or 0) + settled_added
    if endpoint_id in ("aviato.companies.enrich.bulk", "aviato.people.enrich.bulk"):
        lookups = doc.get("lookups") if isinstance(doc.get("lookups"), list) else []
        per_record = credit_micro(credits)
        return per_record * max(1, len(lookups)), credit_micro(settled_credits)
    if per_result:
        raw = query.get("perPage")
        asked = int(raw) if raw is not None and str(raw).isdigit() else _PLATFORM_PAGE_DEFAULT
        asked = max(1, min(asked, _PLATFORM_PAGE_MAX))
        # The documented rider stays in the safety hold. A catalog `settle: base` rule can release
        # it after the response when multi-row balance evidence proves that the provider did not
        # charge or deliver the add-on.
        return credit_micro(credits + asked * per_result), 0
    if cost.get("modifiers"):
        settle_unit = credit_micro(settled_credits) if added != settled_added else 0
        return credit_micro(credits), settle_unit
    return estimate, 0


def _oauth_billed_provider(secrets: dict[int, Secret]):
    """The flagged OAuthProvider whose registry connect this call's bindings ride, or None.
    Three gates: the secret is a REGISTRY connect (`secret.provider` is only ever set by the
    callback of a provider-mode /oauth/start — BYO connects carry ""), the registry entry says the
    upstream bills treg's app (`platform_billed`), and this deployment opted into charging
    (`TREG_OAUTH_BILLED_PROVIDERS`, the kill switch — empty keeps today's free behavior)."""
    billed = get_settings().oauth_billed_set
    if not billed:
        return None
    for s in secrets.values():
        if s.kind == "oauth" and s.provider and s.provider in billed:
            p = oauth_providers.get(s.provider)
            if p is not None and p.platform_billed:
                return p
    return None


def _billed_endpoint_match(service: str, method: str, path: str) -> dict | None:
    """The catalog endpoint a URL-passthrough call to `path` lands on, or None. Exact-path entries
    win over templated ones ({id} → one segment), so `/2/users/me` matches the own-account read and
    not `/2/users/{id}`. Purely for pricing + telemetry — never for routing."""
    best, best_placeholders = None, 99
    for ep in catalog_store.load().by_id.values():
        if ep.get("provider") != service or (ep.get("method") or "GET").upper() != method:
            continue
        template = ep.get("path") or "/"
        placeholders = template.count("{")
        if placeholders >= best_placeholders:
            continue
        pattern = re.sub(r"\{\w+\}", "[^/]+", re.escape(template).replace(r"\{", "{").replace(r"\}", "}"))
        if re.fullmatch(pattern, path):
            best, best_placeholders = ep, placeholders
    return best


def _post_has_link(body: bytes) -> bool:
    """Whether a write body's `text` carries a URL — X prices those at `billed_write_link_usd`
    (13x a plain post). Sniffs only the text field, not the whole body, so a quote-post id or a
    docs URL in some other field can't inflate the price."""
    if not body:
        return False
    try:
        doc = json.loads(body)
    except (ValueError, UnicodeDecodeError):
        return False
    text = doc.get("text") if isinstance(doc, dict) else None
    return bool(isinstance(text, str) and re.search(r"https?://|www\.", text))


def _oauth_billed_estimate(provider, ep: dict | None, method: str, query, body: bytes) -> tuple[int, str, int]:
    """What this oauth-billed call is expected to cost, RAW micro-USD (ledger applies the margin)
    → (estimate_micro, cost_type, unit_micro). A priced catalog entry wins (the curated x.yaml
    carries per-endpoint rates: own-account reads are 5x cheaper, user lookups 2x dearer than the
    default); the provider-level rates cover the extended/passthrough long tail. `unit_micro` is
    the per-resource price a `per_result` settle counts the response against."""
    cv = catalog_store.load().cost_view(ep.get("cost"), provider.service) if ep and ep.get("cost") else None
    # A ZERO price must fall through to the provider rate, not bill zero - on an oauth-billed
    # provider the upstream charges us whatever the catalog says, so `free` there is a catalog bug
    # (a stale ingest), never a fact.
    if cv and cv.get("type") != "free" and cv.get("usd"):
        ctype = str(cv.get("type") or "per_call")
        est = _platform_estimate_micro(cv, query, body)
        if method != "GET" and provider.billed_write_link_usd and _post_has_link(body):
            est = max(est, _usd_to_micro(provider.billed_write_link_usd))
        return est, ctype, (_usd_to_micro(cv["usd"]) if ctype == "per_result" else 0)
    if method == "GET":
        rate = provider.billed_read_usd
        est = _platform_estimate_micro({"type": "per_result", "usd": rate}, query, body)
        return est, "per_result", _usd_to_micro(rate)
    if provider.billed_write_link_usd and _post_has_link(body):
        return _usd_to_micro(provider.billed_write_link_usd), "per_call", 0
    return _usd_to_micro(provider.billed_write_usd), "per_call", 0


async def _billed_marketplace(
    mk: MarketplaceCall | None, provider, tool: Tool, upstream_url: str, *, method: str,
    query: QueryValues, has_body: bool, read_body: Callable[[], Awaitable[bytes]],
) -> MarketplaceCall:
    """Flag (or, for a URL-passthrough call, build) the `MarketplaceCall` that meters an
    oauth-billed relay. The catalog id shape arrives with an `mk` (tier 1/2 — keep its endpoint id
    and telemetry identity); the passthrough shape gets one made here, priced off the catalog
    entry its path lands on so both shapes pay the same price for the same route."""
    body = await read_body() if has_body else b""
    method = method.upper()
    if mk is None:
        path = urlsplit(upstream_url).path or "/"
        ep = _billed_endpoint_match(provider.service, method, path)
        endpoint_id = ep["id"] if ep else f"{provider.service}.passthrough"
        mk = MarketplaceCall(
            tool=tool, upstream=upstream_url, consumed=set(), endpoint_id=endpoint_id,
            provider=provider.service, tier="tool",
            params_hash=_params_hash(endpoint_id, query.multi_items(), body))
    else:
        ep = catalog_store.load().by_id.get(mk.endpoint_id)
    est, ctype, unit = _oauth_billed_estimate(provider, ep, method, query, body)
    mk.billed_oauth, mk.estimate_micro, mk.cost_type, mk.unit_micro = True, est, ctype, unit
    # OAuth-app billing can override a catalog estimate (notably X writes containing a URL), so its
    # response-time basis must be rebuilt from the authoritative billed-app estimate.
    mk.settlement_basis = {
        "when": "response", "amount": {"kind": "observed"},
        "fallback_micro": est, "reserve_micro": est,
    }
    return mk


def _params_hash(endpoint_id: str, query_items: list[tuple[str, str]], body: bytes) -> str:
    """An identity for "this exact call again": sha256 over the endpoint id, the ORDER-INDEPENDENT
    query, and a digest of the body. The body itself is never stored or logged — only its hash — so
    this is safe to keep forever and is the future cache key (plan phase 5, repeat-rate measurement)."""
    h = hashlib.sha256()
    h.update(endpoint_id.encode("utf-8", "replace"))
    for k, v in sorted(query_items):
        h.update(b"\x1f" + f"{k}={v}".encode("utf-8", "replace"))
    h.update(b"\x1e" + (hashlib.sha256(body).digest() if body else b""))
    return h.hexdigest()


def platform_refusal(ep: dict, provider) -> str | None:
    """Why the catalog keeps tier 4 from ever serving `ep`, or None when a platform key would.

    Every clause is a refusal we WANT to be boring: an OAuth provider (a platform key is
    meaningless for one: the credential is a user's own account), or an unpriced/unknown-confidence
    price or the team's own account (`platform_eligible`)."""
    if ep.get("platform_auth") == "anonymous":
        return "keyless"
    if not provider.uses_pasted_secret:
        return "served on the caller's own account"
    if not catalog_store.load().platform_eligible(ep):
        return "not served on treg's key"
    return None


def _platform_offer(ep: dict, provider, org: Org) -> dict | None:
    """May tier 4 serve `ep` for this org, and at what price? The cost view when yes, None when no:
    the catalog refuses it (`platform_refusal`), or nobody enabled the provider here
    (`platform_key_for` - key AND allow-list)."""
    if platform_refusal(ep, provider) is not None or not get_settings().platform_key_for(ep["provider"]):
        return None
    return catalog_store.load().cost_view(ep.get("cost"), ep["provider"]) or None


def sponsored_refusal(ep: dict) -> str | None:
    """Why `resolve_marketplace` can never serve `ep` as a sponsored call on this deployment, or
    None: a sponsored call runs on treg's key or not at all, so a row a team's own authorization
    serves, or one the catalog keeps from tier 4 (`platform_refusal`), is refused. From the catalog
    alone, so the startup check asks the same; a provider with no platform key here is closed at
    startup instead (`bootstrap.check_sponsored_endpoints`)."""
    provider = oauth_providers.get(ep["provider"])
    if provider is None or not provider.base_url:
        return "no provider"
    if connection_authorization.endpoint_methods(ep):
        return "served on the caller's own authorization"
    return platform_refusal(ep, provider)


def anonymous_served(ep: dict) -> dict | None:
    """The team-independent half of `_anonymous_offer`: this deployment serves `ep` keyless and
    free (its cost view), or None. What an open quote or a catalog listing may say without a caller."""
    if ep.get("platform_auth") != "anonymous":
        return None
    cat = catalog_store.load()
    if not cat.platform_eligible(ep):
        return None
    if not get_settings().platform_provider_enabled(ep["provider"]):
        return None
    cost = cat.cost_view(ep.get("cost"), ep["provider"])
    return cost if cost and cost.get("type") == "free" else None


def own_key_fallback_offered(endpoint_id: str, org) -> bool:
    """Whether a call of `endpoint_id` whose own key failed could be served below the own-key tiers
    (treg's key, or a verified keyless route), checked before an own-key fallback starts a child.
    No database: the same pure offers the ladder asks, so a row only a team's grant serves (OAuth)
    or one treg cannot price never starts a child."""
    ep = catalog_store.load().by_id.get(endpoint_id)
    provider = oauth_providers.get(ep["provider"]) if ep else None
    if ep is None or provider is None:
        return False
    if provider.team_accounts:
        # treg's key there is the team's own sub-account, a different account from the one the
        # team's key names: replaying the request on it would act on other objects.
        return False
    try:
        if connection_authorization.select_endpoint_methods(ep, ""):
            return False
    except ValueError:
        return False
    return _platform_offer(ep, provider, org) is not None or _anonymous_offer(ep, org) is not None


def _anonymous_offer(ep: dict, org: Org) -> dict | None:
    """A free catalog fallback that relays without any provider credential.

    The team's own tool or credential is resolved before this function is reached, so the normal
    own-key precedence remains intact. The deployment provider allow-list is still the kill switch.
    Catalog validation confines this mode to verified, free, read-only endpoints.
    """
    return anonymous_served(ep)


def _anonymous_refusal(ep: dict | None, org: Org | None) -> str:
    """Why a keyless public provider's row is not served to this team, in the same order of checks
    as `_anonymous_offer`: only an un-allow-listed provider is "not enabled"."""
    if ep is None or not get_settings().platform_provider_enabled(ep["provider"]):
        return "is a keyless public API that this server has not enabled"
    return ("is a keyless public API, but this tool is not served keyless here: only a verified, "
            "free, read-only catalog tool is")


def _capability_alternatives(ep: dict, *, limit: int = 3, org: Org | None = None) -> list[str]:
    """Other providers' endpoints for the same capability, best first — derived, never hand-written.

    A dead end that names only the provider the caller asked for is the reason one org spent 268
    calls on `meta-ad-library.meta-ads.library.search` while `scrapecreators.…-search-ads` — the
    same `capability` string, on a key treg already holds — sat one row away answering 192 of 208
    calls for fourteen other teams. The refusal knew the capability the whole time.

    Read from `cat.endpoints`, which `_parse` has already stripped of marked rows, so a retirement
    stops being suggested the moment it is marked and no list here needs maintaining. This
    COMPARES, it does not route: treg never fails over on the caller's behalf,
    so this names the options and their prices and leaves the choice where it belongs.

    Deliberately synchronous and I/O-free. Measured success would need `endpoint_stats.observed`
    and a DB round-trip on an error path — which is how a 404 turns into a 500 — and the caller's
    next step, `catalog get`, already ranks the same siblings by observed success.
    """
    capability = ep.get("capability")
    if not capability:  # only curated capabilities can find siblings; nothing is better than a guess
        return []
    cat = catalog_store.load()
    settings = get_settings()
    ranked = []
    for alt in cat.for_capability(capability):
        if alt["id"] == ep["id"] or catalog_store.paused(alt):
            continue
        cost = cat.cost_view(alt.get("cost"), alt["provider"])
        usd = cost.get("usd") if cost else None
        # "Servable" is the caller's real question: not "does another row exist" but "can treg
        # answer it for me right now". Both halves of tier 4, exactly as `_platform_offer` asks.
        # a public row this deployment serves with no key — to this team, when the refusal knows it
        keyless = anonymous_served(alt) is not None and (org is None or _anonymous_offer(alt, org) is not None)
        alt_provider = oauth_providers.get(alt["provider"])
        if not keyless and getattr(alt_provider, "auth_kind", "") == "public":
            continue  # a public API this server does not serve: no key or connection would help
        # a routed row has no key of its own: it is callable when one of its providers is, and
        # otherwise says nothing the providers' own lines do not
        routed = bool(alt.get("routed_children"))
        servable = keyless or (_routed_servable(alt, cat) if routed else bool(
            cat.platform_eligible(alt) and settings.platform_key_for(alt["provider"])))
        if routed and not servable:
            continue
        ranked.append((not servable, usd if usd is not None else float("inf"), alt["id"], usd, servable, keyless))
    if not ranked:
        return []
    ranked.sort()
    lines = [f"another provider serves {capability}:"]
    for _, _, alt_id, usd, servable, keyless in ranked[:limit]:
        price = "price unknown" if usd is None else ("free" if usd == 0 else f"~${usd:g}/call")
        how = ("callable now, no key needed" if keyless else
               "callable now on treg's key" if servable else f"needs your own {alt_id.split('.')[0]} credential")
        lines.append(f"  {alt_id}  {price}  ({how})")
    return lines


def _routed_servable(route: dict, cat) -> bool:
    """Whether treg's own key can serve one child of a routed row that is not paused."""
    settings = get_settings()
    return any(
        (child := cat.by_id.get(cid)) is not None and not catalog_store.paused(child)
        and cat.platform_eligible(child) and settings.platform_key_for(child["provider"])
        for cid in route.get("routed_children") or ())


def _marketplace_no_credential(
    service: str, ep_id: str, provider, ep: dict | None = None, org: Org | None = None,
) -> ResolutionFailed:
    """Tier 3: the actionable dead-end. Every line names a real command; a pasted-key provider
    gets the `secret add` route too (name it for the service so the ladder finds it)."""
    if provider.auth_kind == "public":  # nothing to connect: say why the keyless relay refused
        lines = [f"{ep_id} {_anonymous_refusal(ep, org)}"]
        lines.append(f"  register the tool yourself: treg tool add {service} --base-url {provider.base_url} …")
        lines.extend(_capability_alternatives(ep, org=org) if ep is not None else [])
        # attributed in `_anonymous_refusal`'s order, so the log names the reason the caller reads
        ours = ep is not None and _platform_key_missing(ep, provider)  # not allow-listed: treg's side
        return ResolutionFailed("credential_missing", status_code=404, detail="\n".join(lines),
                                log_kind="platform_key_missing" if ours else None)
    lines = [f"no {service} credential in this org — {ep_id} is a marketplace endpoint"]
    if ep is not None and ep.get("platform_blocked"):
        lines.append(f"  treg's own key cannot serve it: {ep['platform_blocked']}")
    lines.append(f"  connect one:  treg connections connect --provider {service}")
    if provider.uses_pasted_secret:
        lines.append(f"  or add a key: treg secret add {service} --env-var {service.upper().replace('-', '_')}_API_KEY")
    lines.append(f"  or register the tool yourself: treg tool add {service} --base-url {provider.base_url} …")
    if ep is not None:
        lines.extend(_capability_alternatives(ep, org=org))
    ours = ep is not None and _platform_key_missing(ep, provider)
    return ResolutionFailed("credential_missing", status_code=404, detail="\n".join(lines),
                            log_kind="platform_key_missing" if ours else None)


def _platform_key_missing(ep: dict, provider) -> bool:
    """Would treg serve `ep` without the team's credential (its own key, or the anonymous
    fallback) but for this deployment's key or allow-list for the provider?"""
    if not catalog_store.load().platform_eligible(ep):
        return False
    settings = get_settings()
    if ep.get("platform_auth") == "anonymous":
        return not settings.platform_provider_enabled(ep["provider"])
    return provider.uses_pasted_secret and not settings.platform_key_for(ep["provider"])


def _marketplace_upstream(
    ep: dict, provider, query_params, authorization_method: str = "",
) -> tuple[str, set[str]]:
    """The full upstream URL for an endpoint-id call, with `{placeholder}` path params filled from
    the caller's query params (they are consumed — dropped from the relayed query). A placeholder
    the provider's credential fills (`credential_path_params`) stays for the relay. Missing
    required params fail HERE, before a credential is touched or money spent."""
    path = (ep.get("authorization_paths") or {}).get(authorization_method) or ep["path"] or "/"
    inp = ep.get("input") or {}
    for where in ("pathParams", "queryParams"):
        for name, spec in (inp.get(where) or {}).items():
            allowed = tuple((spec or {}).get("authorization_methods") or ())
            if (authorization_method and allowed and authorization_method not in allowed
                    and query_params.get(name) is not None):
                raise ResolutionFailed(
                    "catalog_parameter_invalid", status_code=400, parameter=f"{where}.{name}",
                    rule="authorization_method", detail=(
                        f"{ep['id']} does not accept {name} with {authorization_method}; "
                        f"choose {', '.join(allowed)} or remove {name}"))
    consumed = set()
    credential_filled = getattr(provider, "credential_path_params", frozenset())
    for name in re.findall(r"{(\w+)}", path):
        if name in credential_filled:
            consumed.add(name)  # the relay fills it from the credential; a caller value is dropped
            continue
        value = query_params.get(name)
        if value is None:
            raise ResolutionFailed(
                "catalog_parameter_invalid", status_code=400, parameter=f"pathParams.{name}",
                rule="required", detail=(
                    f"{ep['id']} needs --query {name}=<value> "
                    f"(a path parameter of {ep['path']})"))
        # Agents often pass `siteUrl` straight from GSC's sites list, where it may already be
        # encoded: a value with a real %HH escape is decoded first, then every value is encoded
        # exactly once as one segment.
        if pathsegment.is_dot_segment(value):
            raise ResolutionFailed(
                "catalog_parameter_invalid", status_code=400, parameter=f"pathParams.{name}",
                rule="type", detail=f"{ep['id']} requires a non-dot path segment for {name}")
        rendered = pathsegment.encode(value)
        path = path.replace("{%s}" % name, rendered)
        consumed.add(name)
    required = [k for k, v in (inp.get("queryParams") or {}).items()
                if isinstance(v, dict) and v.get("required")
                and (not v.get("authorization_methods")
                     or authorization_method in v["authorization_methods"])
                and query_params.get(k) is None]
    if required:
        raise ResolutionFailed(
            "catalog_parameter_invalid", status_code=400, parameter=f"queryParams.{required[0]}",
            rule="required", detail=(
                f"{ep['id']} requires --query "
                + " --query ".join(f"{k}=<value>" for k in required)))
    return provider.base_url.rstrip("/") + "/" + path.lstrip("/"), consumed


def _refused_key(name: str) -> str:
    """An undeclared or repeated key may itself contain pasted data."""
    return name if re.fullmatch(r"[\w][\w.\[\]-]{0,31}", name) else "<unknown>"


class _DuplicateJsonKey(ValueError):
    pass


def _strict_json_object(body: bytes, ep_id: str) -> dict:
    """Parse a platform request without accepting ambiguous duplicate JSON keys."""
    document = _strict_json(body, ep_id)
    if not isinstance(document, dict):
        raise ResolutionFailed(
            "catalog_parameter_invalid", status_code=400, parameter="body", rule="type",
            detail=f"{ep_id} requires a JSON object request body",
        )
    return document


def _strict_json_task_objects(body: bytes, ep_id: str) -> list[dict]:
    """A JSON object, or the array of task objects some providers take (DataForSEO), as a list."""
    document = _strict_json(body, ep_id)
    tasks = document if isinstance(document, list) else [document]
    if not tasks or not all(isinstance(task, dict) for task in tasks):
        raise ResolutionFailed(
            "catalog_parameter_invalid", status_code=400, parameter="body", rule="type",
            detail=f"{ep_id} requires a JSON object or an array of JSON objects as the request body",
        )
    return tasks


def _strict_json(body: bytes, ep_id: str) -> object:
    def object_pairs(pairs):
        result = {}
        for name, value in pairs:
            if name in result:
                raise _DuplicateJsonKey(_refused_key(name))
            result[name] = value
        return result

    try:
        document = json.loads(body, object_pairs_hook=object_pairs)
    except _DuplicateJsonKey as exc:
        raise ResolutionFailed(
            "catalog_parameter_invalid", status_code=400, parameter=f"body.{exc}", rule="repeat",
            detail=f"{ep_id} request body repeats JSON field {str(exc)!r}",
        ) from None
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise ResolutionFailed(
            "catalog_parameter_invalid", status_code=400, parameter="body", rule="json",
            detail=f"{ep_id} requires a JSON request body",
        ) from None
    return document


def _input_spec(input_schema: dict, dotted: str) -> dict | None:
    """Find a catalog body-field spec across the direct-map and nested-properties shapes."""
    current: object = input_schema.get("body") or {}
    for part in dotted.split("."):
        if not isinstance(current, dict):
            return None
        if part in current:
            current = current[part]
        else:
            current = (current.get("properties") or {}).get(part)
    return current if isinstance(current, dict) else None


def _document_value(document: object, dotted: str) -> object:
    current = document
    for part in dotted.split("."):
        if not isinstance(current, dict) or part not in current:
            return None
        current = current[part]
    return current


def _document_has(document: object, dotted: str) -> bool:
    current = document
    for part in dotted.split("."):
        if not isinstance(current, dict) or part not in current:
            return False
        current = current[part]
    return True


def _enforce_catalog_query(ep: dict, query: QueryValues, has_body: bool) -> None:
    """Opt-in catalog contract on every credential tier; raw own-tool relays are unaffected.

    A strict GET tool accepts only its declared query and path fields, once each. No request is rewritten,
    and invalid values are never echoed (they may be accidentally supplied session credentials).
    """
    if not ep.get("strict_query"):
        return
    inputs = ep.get("input") or {}
    fields = (inputs.get("queryParams") or {}) | (inputs.get("pathParams") or {})
    values: dict[str, str] = {}
    invalid = ("body", "undeclared") if has_body else None
    for name, value in query.multi_items():
        spec = fields.get(name)
        where = "pathParams" if name in (inputs.get("pathParams") or {}) else "queryParams"
        if not isinstance(spec, dict):
            invalid = invalid or (f"queryParams.{_refused_key(name)}", "undeclared")
        elif name in values:
            invalid = invalid or (f"{where}.{name}", "repeat")
        elif spec.get("enum") is not None and value not in [params.wire(e) for e in spec["enum"]]:
            invalid = invalid or (f"{where}.{name}", "enum")
        values[name] = value
    missing = [name for name, spec in fields.items() if spec.get("required") and not values.get(name)]
    if missing and not invalid:
        where = "pathParams" if missing[0] in (inputs.get("pathParams") or {}) else "queryParams"
        invalid = (f"{where}.{missing[0]}", "required")
    if invalid:
        parameter, rule = invalid
        constraint: dict = {"parameter": parameter, "rule": rule}
        if parameter == "body":
            message = "This endpoint takes only URL parameters. Omit the request body."
        elif rule == "undeclared":
            unknown = sorted({_refused_key(key) for key in values.keys() - fields.keys()})
            accepted = sorted(fields)
            constraint.update(undeclared=unknown, accepted=accepted)
            if missing:
                constraint["missing"] = missing
            message = f"Undeclared query parameters: {', '.join(unknown)}. Accepted: {', '.join(accepted)}."
        elif rule == "required":
            constraint["missing"] = missing
            message = f"Missing required URL parameters: {', '.join(missing)}."
        elif rule == "enum":
            allowed = fields[parameter.partition(".")[2]]["enum"]
            constraint["allowed"] = allowed
            message = f"{parameter} {params.enum_reason(allowed)}."
        else:
            message = f"{parameter} must be sent once."
        raise ResolutionFailed(
            "catalog_parameter_invalid", status_code=400, parameter=parameter, rule=rule,
            detail={"error": "catalog_parameter_invalid", "endpoint_id": ep["id"],
                    "message": message, "constraint": constraint},
        )


def _parameter_refused(ep: dict, parameter: str, rule: str, reason: str) -> ResolutionFailed:
    """A declared parameter the request breaks: named, with the declared rule, never the value."""
    return ResolutionFailed(
        "catalog_parameter_invalid", status_code=400, rule=rule, detail={
            "error": "catalog_parameter_invalid", "endpoint_id": ep["id"], "parameter": parameter,
            "rule": rule, "message": f"{ep['id']}: {parameter} {reason}. Nothing was charged.",
        },
    )


def _query_refusal(ep: dict, query: QueryValues) -> tuple[str, str, str] | None:
    """(parameter, rule, reason) of the first declared query or path parameter the request sends
    that breaks its declaration (`catalog.params.check`, reading each string by its declared type),
    else None. An undeclared parameter is relayed as sent."""
    inputs = ep.get("input") or {}
    declared = {**{name: ("queryParams", spec) for name, spec in (inputs.get("queryParams") or {}).items()},
                **{name: ("pathParams", spec) for name, spec in (inputs.get("pathParams") or {}).items()}}
    sent: dict[str, list[str]] = {}
    for name, value in query.multi_items():
        sent.setdefault(name, []).append(value)
    for name, values in sent.items():
        location, spec = declared.get(name, (None, None))
        if isinstance(spec, dict) and (
                found := params.check(spec, values[0] if len(values) == 1 else values, text=True, enum_examples=True)):
            return f"{location}.{name}", *found
    return None


def param_check_refuses() -> bool:
    """Whether the parameter check refuses (`TREG_PARAM_CHECK=refuse`) or only logs."""
    return get_settings().param_check == "refuse"


def would_refuse(endpoint_id: str, parameter: str, rule: str, tier: str, road: str) -> None:
    """One `catalog_parameter_would_refuse` line for a request the check lets through in log mode:
    the endpoint, the parameter, the rule it breaks, the tier and the road, never the value."""
    _param_log.info("%s %s", "catalog_parameter_would_refuse", json.dumps(
        {"endpoint_id": endpoint_id, "parameter": parameter, "rule": rule, "tier": tier, "road": road},
        separators=(",", ":")))


def _enforce_declared_query(ep: dict, query: QueryValues) -> tuple[str, str] | None:
    """Every declared query and path parameter the request sends meets its declaration, on every
    tier, before anything is held: refused in refuse mode, else (parameter, rule) to log."""
    if refused := _query_refusal(ep, query):
        if param_check_refuses():
            raise _parameter_refused(ep, *refused)
        return refused[0], refused[1]
    return None


class _Repeated(list):
    """Every value of a field a JSON object repeats: which one a provider reads is its own choice,
    so each is checked."""


def _all_pairs(pairs: list[tuple[str, object]]) -> dict:
    document: dict = {}
    for name, value in pairs:
        if name not in document:
            document[name] = value
        elif isinstance(document[name], _Repeated):
            document[name].append(value)
        else:
            document[name] = _Repeated([document[name], value])
    return document


def _each(value: object) -> list:
    return list(value) if isinstance(value, _Repeated) else [value]


def _field_values(document: dict, name: str) -> list:
    """Every value sent for a declared body field: a key of that name, else the dotted path."""
    if name in document:
        return _each(document[name])
    current: list = [document]
    for part in name.split("."):
        current = [v for c in current if isinstance(c, dict) and part in c for v in _each(c[part])]
    return current


def _body_refusal(ep: dict, body: bytes) -> tuple[str, str, str] | None:
    """(parameter, rule, reason) of the first declared body field the request sends that breaks
    its declaration (`catalog.params.check`), else None. A JSON array body (a list of task objects) is read
    task by task, a form body as strings by the declared types, and every value of a repeated JSON
    field is checked; a body that does not parse is relayed for the provider to judge. A multipart
    body is not read."""
    inputs = ep.get("input") or {}
    fields, whole = catalog_params.body_fields(inputs.get("body"))
    text = inputs.get("bodyType") == "form"
    if not body or (not fields and whole is None) or inputs.get("bodyType") == "multipart":
        return None
    if text:
        try:
            pairs = parse_qsl(body.decode("utf-8"), keep_blank_values=True)
        except UnicodeDecodeError:
            return None
        form: dict[str, list[str]] = {}
        for name, value in pairs:
            form.setdefault(name, []).append(value)
        parsed: object = {name: v[0] if len(v) == 1 else v for name, v in form.items()}
    else:
        try:
            parsed = json.loads(body, object_pairs_hook=_all_pairs)
        except (ValueError, UnicodeDecodeError, RecursionError):
            return None
        if whole is not None:
            found = params.check(whole, parsed, enum_examples=True)
            return ("body", *found) if found else None
    tasks = isinstance(parsed, list)
    for index, document in enumerate(parsed if tasks else [parsed]):
        if not isinstance(document, dict):
            continue
        prefix = f"body.{index}." if tasks else "body."
        for name, spec in fields.items():
            values = _field_values(document, name)
            if not isinstance(spec, dict) or not values:
                continue
            for value in values:
                if found := params.check(spec, value, text=text, enum_examples=True):
                    return prefix + name, *found
    return None


def _enforce_catalog_body(ep: dict, body: bytes) -> tuple[str, str] | None:
    """Every declared body field the request sends meets its declaration (`_body_refusal`), on
    every tier, before anything is held: refused in refuse mode, else (parameter, rule) to log.
    The body is never rewritten.

    ``strict_body`` and ``body_allowlist`` are the opt-in exceptions for a catalog tool whose
    advertised contract is intentionally smaller than the upstream surface, refused in either
    mode: the body must be one JSON object and its arrays meet their item enum and count;
    ``body_allowlist`` also refuses undeclared fields and absent required ones, holds each declared
    scalar to its type, enum and numeric bounds, and reads `item_required_all`/`item_required_any`
    on an array of objects. A team's raw tool remains a faithful relay.
    """
    if ep.get("strict_body") or ep.get("body_allowlist"):
        _enforce_strict_body(ep, body)
    if refused := _body_refusal(ep, body):
        if param_check_refuses():
            raise _parameter_refused(ep, *refused)
        return refused[0], refused[1]
    return None


def _body_allowlist_detail(ep_id: str, fields: dict, document: dict, unknown: list[str],
                           missing: list[str]) -> dict:
    """The refusal names each refused key, the body fields the row takes (with their notes), and,
    for a refused key a declared property lists in its `formerly` (the same meaning under an
    earlier body), where it goes. A property of the same name is not enough: an upstream may
    keep a name and change what it matches."""
    declared = sorted(fields.items())
    accepted = {name: (spec.get("note") or "") if isinstance(spec, dict) else "" for name, spec in declared}
    nested: dict[str, list[str]] = {}
    paths: dict[str, str] = {}
    for name, spec in declared:
        properties = spec.get("properties") if isinstance(spec, dict) else None
        if isinstance(properties, dict):
            nested[name] = sorted(properties)
            for prop in nested[name]:
                prop_spec = properties[prop]
                for key in (prop_spec.get("formerly") or []) if isinstance(prop_spec, dict) else []:
                    paths.setdefault(key, f"{name}.{prop}")
    # an empty value is not moved: the new field may need at least one, and it filtered nothing
    moves = {key: paths[key] for key in unknown
             if key in paths and document.get(key) not in (None, "", [], {})}
    children = {
        name: [prop for prop, prop_spec in sorted(fields[name]["properties"].items())
               if isinstance(prop_spec, dict) and prop_spec.get("required") is True]
        for name in missing
        if isinstance(fields.get(name), dict) and isinstance(fields[name].get("properties"), dict)
    }
    children = {name: props for name, props in children.items() if props}
    unknown = [_refused_key(key) for key in unknown]
    parts = []
    if unknown:
        parts.append(f"{ep_id} does not take body field{'s' if len(unknown) > 1 else ''} "
                     f"{', '.join(unknown)}.")
    if missing:
        parts.append(f"It requires body field{'s' if len(missing) > 1 else ''} {', '.join(missing)}.")
    parts.extend(f"body.{name} requires: {', '.join(props)}." for name, props in children.items())
    parts.append(f"Its body takes only: {', '.join(accepted)}.")
    parts.extend(f"Send {key} as body.{path}." for key, path in moves.items())
    if unknown:
        parts.extend(f"body.{name} takes: {', '.join(props)}." for name, props in nested.items())
        parts.extend(
            f"body.{name}: {spec['note']}." for name, spec in declared
            if isinstance(spec, dict) and "object" in params.types_of(spec) and spec.get("note")
            and name not in nested
        )
    return {
        "error": "catalog_parameter_invalid",
        "endpoint_id": ep_id,
        "message": " ".join(parts),
        **({"undeclared": unknown} if unknown else {}),
        **({"missing": missing} if missing else {}),
        "accepted": accepted,
        **({"move": moves} if moves else {}),
        **({"requires": {name: [f"{name}.{prop}" for prop in props] for name, props in children.items()}}
           if children else {}),
    }


def _next_page_only(ep: dict, document: dict) -> bool:
    """Whether the request is a Sixtyfour next page. Sixtyfour refuses a cursor sent with any other
    field and carries the first page's bounds over, so those fields bind the first page only."""
    return ep["id"] == "sixtyfour.people.search" and set(document) == {"cursor"} and bool(document["cursor"])


def _enforce_strict_body(ep: dict, body: bytes) -> None:
    document = _strict_json_object(body, ep["id"])
    fields = (ep.get("input") or {}).get("body") or {}
    if ep.get("body_allowlist"):
        unknown = sorted(set(document) - set(fields))
        missing = sorted(
            name for name, spec in fields.items()
            if isinstance(spec, dict) and spec.get("required") and not _next_page_only(ep, document)
            and (name not in document or document.get(name) in (None, ""))
        )
        if unknown or missing:
            raise ResolutionFailed(
                "catalog_parameter_invalid", status_code=400,
                parameter=f"body.{(unknown or missing)[0]}",
                rule="undeclared" if unknown else "required",
                detail=_body_allowlist_detail(ep["id"], fields, document, unknown, missing),
            )
        scalar_types = {
            "string": lambda value: isinstance(value, str),
            "integer": lambda value: isinstance(value, int) and not isinstance(value, bool),
            "number": lambda value: isinstance(value, (int, float)) and not isinstance(value, bool),
            "boolean": lambda value: isinstance(value, bool),
            "object": lambda value: isinstance(value, dict),
        }
        for name, value in document.items():
            spec = fields.get(name)
            if not isinstance(spec, dict):
                continue
            declared = spec.get("type") if isinstance(spec.get("type"), str) else None
            checker = scalar_types.get(declared)
            invalid = "type" if checker is not None and not checker(value) else None
            if (not invalid and declared != "array"
                    and spec.get("enum") is not None and value not in spec["enum"]):
                invalid = "enum"
            if not invalid and declared in {"integer", "number"}:
                minimum, maximum = spec.get("min"), spec.get("max")
                if ((isinstance(minimum, (int, float)) and value < minimum)
                        or (isinstance(maximum, (int, float)) and value > maximum)):
                    invalid = "range"
            if invalid:
                # Strict JSON types also reject numeric strings and explicit nulls.
                violation = params.check({**spec, "required": True}, None if invalid == "type" else value,
                                         enum_examples=True)
                reason = violation[1] if violation else f"must meet the declared {invalid} constraint"
                raise _parameter_refused(ep, f"body.{name}", invalid, reason)
    for name, spec in fields.items():
        if not isinstance(spec, dict) or spec.get("type") != "array":
            continue
        if name not in document and not spec.get("required"):
            continue
        value = document.get(name)
        minimum, maximum = spec.get("minItems"), spec.get("maxItems")
        allowed = (spec.get("items") or {}).get("enum")
        broken = None if isinstance(value, list) else "type"
        if not broken and allowed is not None and not all(item in allowed for item in value):
            broken = "enum"
        if not broken and ((isinstance(minimum, int) and len(value) < minimum)
                           or (isinstance(maximum, int) and len(value) > maximum)):
            broken = "range"
        if broken:
            if broken == "enum":
                message = f"Each item in body.{name} {params.enum_reason(allowed)}"
            elif broken == "range":
                if isinstance(minimum, int) and isinstance(maximum, int):
                    expected = f"between {minimum} and {maximum}" if minimum != maximum else f"exactly {minimum}"
                else:
                    expected = f"at least {minimum}" if isinstance(minimum, int) else f"at most {maximum}"
                message = f"{ep['id']} requires {expected} item in body.{name}"
            else:
                message = f"{ep['id']} requires an array in body.{name}"
            raise ResolutionFailed(
                "catalog_parameter_invalid", status_code=400, rule=broken, detail={
                    "error": "catalog_parameter_invalid",
                    "endpoint_id": ep["id"],
                    "parameter": f"body.{name}",
                    "rule": broken,
                    "message": message,
                    **({"allowed": allowed} if broken == "enum" else {}),
                },
            )
        if ep.get("body_allowlist") and isinstance(value, list):
            required_all = spec.get("item_required_all") or []
            required_any = spec.get("item_required_any") or []
            for index, item in enumerate(value):
                if not (required_all or required_any):
                    break
                present = ({field for field, field_value in item.items()
                            if field_value not in (None, "", [])} if isinstance(item, dict) else set())
                missing = [field for field in required_all if field not in present]
                needs_any = required_any and not set(required_any) & present
                if missing or needs_any:
                    needs = []
                    if missing:
                        needs.append(", ".join(missing))
                    if needs_any:
                        needs.append("at least one of " + ", ".join(required_any))
                    raise ResolutionFailed(
                        "catalog_parameter_invalid", status_code=400, rule="required", detail={
                            "error": "catalog_parameter_invalid", "endpoint_id": ep["id"],
                            "parameter": f"body.{name}.{index}",
                            "message": f"body.{name}.{index} requires " + " and ".join(needs),
                        },
                    )


def _request_headers(headers) -> dict[str, str]:
    if headers is None:
        return {}
    if hasattr(headers, "raw"):
        return {
            name.decode("latin-1").lower(): value.decode("latin-1")
            for name, value in headers.raw
        }
    return {str(name).lower(): str(value) for name, value in headers.items()}


def _request_header_values(headers, wanted: str) -> list[str]:
    """Preserve duplicates for fixed-header checks; ambiguity must not reach the provider."""
    wanted = wanted.lower()
    if headers is None:
        return []
    if hasattr(headers, "raw"):
        return [value.decode("latin-1") for name, value in headers.raw
                if name.decode("latin-1").lower() == wanted]
    return [str(value) for name, value in headers.items() if str(name).lower() == wanted]


def _multipart_fields(body: bytes, content_type: str, ep_id: str) -> dict[str, object]:
    """Read text fields for policy checks without changing the relayed multipart bytes."""
    try:
        message = BytesParser(policy=policy.default).parsebytes(
            b"Content-Type: " + content_type.encode("latin-1")
            + b"\r\nMIME-Version: 1.0\r\n\r\n" + body
        )
        if not message.is_multipart():
            raise ValueError("not multipart")
        fields: dict[str, object] = {}
        for part in message.iter_parts():
            name = part.get_param("name", header="content-disposition")
            if not name or part.get_filename() is not None:
                continue
            value = part.get_content()
            if name in fields:
                current = fields[name]
                fields[name] = [*current, value] if isinstance(current, list) else [current, value]
            else:
                fields[name] = value
        return fields
    except Exception as exc:
        raise ResolutionFailed(
            "catalog_parameter_invalid", status_code=400, parameter="body", rule="type",
            detail=f"{ep_id} requires a valid multipart/form-data request body",
        ) from exc


def _request_body_document(ep: dict, body: bytes, headers) -> dict:
    content_type = _request_headers(headers).get("content-type", "")
    if content_type.lower().startswith("multipart/form-data"):
        return _multipart_fields(body, content_type, ep["id"])
    return _strict_json_object(body, ep["id"])


_APOLLO_WEBHOOK_PARAMS = frozenset({
    "reveal_phone_number", "webhook_url", "poll_only", "run_waterfall_email", "run_waterfall_phone",
})
# Boolean switches whose exact `false` asks for the documented default (no phone, no waterfall, no
# webhook), so it reaches Apollo unchanged; any other spelling stays refused.
_APOLLO_FALSE_ALLOWED = _APOLLO_WEBHOOK_PARAMS - {"webhook_url"}
_ASCII_INT = re.compile(r"[0-9]+")
_ASCII_DECIMAL = re.compile(r"[0-9]+(?:\.[0-9]+)?")


def _query_value(raw: str, expected: object) -> object:
    """Read a query string as the pinned value's type. Only plain ASCII spellings count: `int()`
    also accepts Unicode digits, signs, spaces and underscores that an upstream may not parse."""
    if isinstance(expected, bool):
        return {"true": True, "false": False}.get(raw)
    if isinstance(expected, int):
        return int(raw) if _ASCII_INT.fullmatch(raw) else None
    if isinstance(expected, float):
        return float(raw) if _ASCII_DECIMAL.fullmatch(raw) else None
    return raw


def _enforce_platform_check(ep: dict, body: bytes, query) -> None:
    """On treg's key, a row's `platform_check` plugin reads the request (a body as a strict JSON
    object, or as the strict JSON array a row whose input declares its whole body an array takes)
    before any hold; a reason it returns refuses the call. A plugin that raises refuses it too: a
    check that cannot run never serves the request."""
    rule = ep.get("platform_check")
    if not rule:
        return
    _fields, whole = catalog_params.body_fields((ep.get("input") or {}).get("body"))
    strict = _strict_json if params.takes_list(whole) else _strict_json_object
    document = strict(body, ep["id"]) if body else {}
    items = query.multi_items() if query is not None else []
    request = plugins.Request(method=ep.get("method") or "GET",
                              query=settlement_basis.request_evidence(items, b"")["queryParams"],
                              body=document)
    try:
        reason = plugins.resolve(rule["plugin"], ep["provider"])(request)
    except Exception as exc:  # noqa: BLE001 - fail closed, and never echo the request
        logging.getLogger("treg.plugins").error("platform check %s raised %s", rule["plugin"], type(exc).__name__)
        reason = {"message": "treg could not check this request for its key"}
    if reason is None:
        return
    detail = {"error": "catalog_parameter_invalid", "endpoint_id": ep["id"],
              **{key: reason[key] for key in ("parameter", "expected") if key in reason},
              "message": reason["message"]}
    raise ResolutionFailed("catalog_parameter_invalid", status_code=400, rule="platform", detail=detail)


def _enforce_platform_query(ep: dict, query) -> None:
    """`platform_query: declared`: on treg's key the query and path carry only the names the row
    declares, so a parameter a provider also reads (a caller's own token, in any spelling its parser
    takes) never reaches it."""
    if ep.get("platform_query") != "declared":
        return
    inputs = ep.get("input") or {}
    declared = set(inputs.get("queryParams") or {}) | set(inputs.get("pathParams") or {})
    names = [name for name, _ in query.multi_items()] if query is not None else []
    if unknown := sorted({_refused_key(name) for name in names if name not in declared}):
        expected = "only " + ", ".join(sorted(declared)) if declared else "no query options"
        raise ResolutionFailed(
            "catalog_parameter_invalid", status_code=400, rule="platform", detail={
                "error": "catalog_parameter_invalid",
                "endpoint_id": ep["id"],
                "parameter": "queryParams",
                "undeclared": unknown, "accepted": sorted(declared),
                "expected": expected,
                "message": f"Platform calls to {ep['id']} take {expected}. "
                           "Connect your own key for other options",
            },
        )


def _spool_evidence_paths(ep: dict, cost: dict) -> tuple[str, ...]:
    """What a spooled answer must keep for settlement: the top-level objects its usage terms read,
    and the leaf its `expect` success rule compares; for a v2 row, every answer path its outcome
    and settle rules read, up to the first `*` or filter. Everything else stays on disk."""
    if not ep.get("spooled_response"):
        return ()
    if schema.is_v2(ep):
        return call_cost.evidence_paths(ep)
    rule = (ep.get("expect") or {}).get("json_path")
    return settlement_basis.usage_roots(cost) + ((str(rule),) if rule else ())


def _enforce_platform_request(ep: dict, body: bytes, headers=None, query=None) -> None:
    """Check explicit platform constraints and fixed pricing selectors before reserve/relay.

    Catalog tables may price several rows on one upstream path. A table condition whose body field
    has a singleton enum is the row identity, not caller choice: accepting another value lets a cheap
    row reserve for an expensive model. An absent field whose declared default is that value passes,
    since the table prices it at the default. These pins never apply to a team's own key, which meets
    only the declarations every tier is held to.
    """
    if ep.get("id") == "leadocean.people.search":
        limits = [value for name, value in query.multi_items() if name == "limit"] if query is not None else []
        if len(limits) != 1 or re.fullmatch(r"(?:[1-9]|10)", limits[0]) is None:
            raise ResolutionFailed(
                "catalog_parameter_invalid", status_code=400, rule="platform", detail={
                    "error": "catalog_parameter_invalid", "endpoint_id": ep["id"],
                    "parameter": "queryParams.limit", "expected": "an explicit integer from 1 to 10",
                    "message": "LeadOcean shared-key people search requires an explicit limit from 1 to 10; "
                               "connect your own key for larger searches",
                },
            )

    if ep.get("id") in {"apollo.people.enrich", "apollo.people.bulk_enrich"} and query is not None:
        # These answer later at the caller's webhook, outside the response settlement reads, and
        # the phone and waterfall reveals draw credits the 1-credit hold never covered.
        for name, raw in query.multi_items():
            if name in _APOLLO_FALSE_ALLOWED and _query_value(raw, False) is False:
                continue
            if name in _APOLLO_WEBHOOK_PARAMS:
                raise ResolutionFailed(
                    "catalog_parameter_invalid", status_code=400, rule="platform", detail={
                        "error": "catalog_parameter_invalid", "endpoint_id": ep["id"],
                        "parameter": f"queryParams.{name}",
                        "message": "Apollo phone, waterfall and webhook options are not available on "
                                   "the shared key; connect your own key for them",
                    },
                )

    if ep.get("provider") == "octen" and ep.get("id") in _OCTEN_ENDPOINTS:
        from . import octen
        invalid = octen.invalid_platform_parameter(ep["id"], body)
        if invalid:
            raise ResolutionFailed(
                "catalog_parameter_invalid", status_code=400, rule="platform", detail={
                    "error": "catalog_parameter_invalid", "endpoint_id": ep["id"],
                    "parameter": invalid,
                    "message": "Octen platform calls require a bounded request; connect your own key "
                               "for the upstream range",
                },
            )

    if ep.get("provider") == "enrichlayer":
        from . import enrichlayer
        invalid = enrichlayer.invalid_platform_parameter(
            ep["id"], dict(query.multi_items()) if query else {}, ep.get("cost") or {})
        if invalid:
            raise ResolutionFailed(
                "catalog_parameter_invalid", status_code=400, rule="platform", detail={
                    "error": "catalog_parameter_invalid", "endpoint_id": ep["id"],
                    "parameter": invalid,
                    "message": "Enrichlayer shared-key calls require a bounded, priced request; "
                               "connect your own key for other options.",
                },
            )

    _enforce_platform_check(ep, body, query)
    _enforce_platform_query(ep, query)

    input_schema = ep.get("input") or {}
    rules = ep.get("platform_request") or {}
    # A path pin names WHAT the shared key is spent on (Google AI's `model`): the price row and
    # usage rates are that model's. Accepting any other value would let one catalog row run a
    # different model on treg's key at the wrong rates.
    for path, expected in sorted(rules.items()):
        if not str(path).startswith("pathParams."):
            continue
        name = str(path).split(".", 1)[1]
        allowed = expected if isinstance(expected, list) else [expected]
        if (query.get(name) if query is not None else None) not in [str(value) for value in allowed]:
            raise ResolutionFailed(
                "catalog_parameter_invalid", status_code=400, rule="platform", detail={
                    "error": "catalog_parameter_invalid", "endpoint_id": ep["id"],
                    "parameter": f"pathParams.{name}", "expected": allowed,
                    "message": f"{ep['id']} serves {name} " + ", ".join(map(str, allowed))
                               + " on treg's key; connect your own key for other values",
                })
    for path, expected in sorted(rules.items()):
        if not str(path).startswith("headers."):
            continue
        name = str(path).split(".", 1)[1].lower()
        supplied = _request_header_values(headers, name)
        if expected is None:
            if supplied:
                raise ResolutionFailed(
                    "catalog_parameter_invalid", status_code=400, rule="platform", detail={
                        "error": "catalog_parameter_invalid", "endpoint_id": ep["id"],
                        "parameter": f"headers.{name}",
                        "message": f"{ep['id']} does not take header {name} on treg's key; "
                                   "connect your own key to use it",
                    },
                )
            continue
        if supplied != [str(expected)]:
            raise ResolutionFailed(
                "catalog_parameter_invalid", status_code=400, rule="platform", detail={
                    "error": "catalog_parameter_invalid", "endpoint_id": ep["id"],
                    "parameter": f"headers.{name}", "expected": expected,
                    "message": f"{ep['id']} requires header {name}: {expected}",
                },
            )
    for path, expected in sorted(rules.items()):
        if not str(path).startswith("queryParams."):
            continue
        name = str(path).split(".", 1)[1]
        supplied = [value for key, value in query.multi_items() if key == name] \
            if query is not None else []
        if expected is None:
            if supplied:
                raise ResolutionFailed(
                    "catalog_parameter_invalid", status_code=400, rule="platform", detail={
                        "error": "catalog_parameter_invalid", "endpoint_id": ep["id"],
                        "parameter": f"queryParams.{name}",
                        "message": f"{ep['id']} does not take query parameter {name} on treg's key; "
                                   "connect your own key to use it",
                    },
                )
            continue
        allowed = expected if isinstance(expected, list) else [expected]
        if len(supplied) != 1 or all(_query_value(supplied[0], value) != value for value in allowed):
            raise ResolutionFailed(
                "catalog_parameter_invalid", status_code=400, rule="platform", detail={
                    "error": "catalog_parameter_invalid", "endpoint_id": ep["id"],
                    "parameter": f"queryParams.{name}", "expected": expected,
                    "message": f"{ep['id']} requires query parameter {name}={expected}",
                },
            )
    absent = sorted(str(path).removeprefix("body.") for path, value in rules.items()
                    if str(path).startswith("body.") and value is None)
    if absent:
        document = _request_body_document(ep, body, headers)
        for path in absent:
            if _document_has(document, path):
                raise ResolutionFailed(
                    "catalog_parameter_invalid", status_code=400, rule="platform", detail={
                        "error": "catalog_parameter_invalid", "endpoint_id": ep["id"],
                        "parameter": f"body.{path}",
                        "message": f"{ep['id']} does not take body field {path} on treg's key; "
                                   "connect your own key to use it",
                    },
                )
    selectors: dict[str, object] = {
        path.removeprefix("body."): value
        for path, value in rules.items() if str(path).startswith("body.") and value is not None
    }
    pinned = set(selectors)
    defaulted: set[str] = set()
    for row in (ep.get("cost") or {}).get("table") or []:
        for path in (row.get("when") or {}):
            if not str(path).startswith("body."):
                continue
            relative = str(path)[len("body."):]
            spec = _input_spec(input_schema, relative)
            allowed = spec.get("enum") if spec else None
            if isinstance(allowed, list) and len(allowed) == 1:
                selectors[relative] = allowed[0]
                if (relative not in pinned and "default" in spec
                        and type(spec["default"]) is type(allowed[0]) and spec["default"] == allowed[0]):
                    defaulted.add(relative)
    if not selectors:
        return
    document = _request_body_document(ep, body, headers)
    if isinstance(document, dict) and _next_page_only(ep, document):
        return
    for path, expected in sorted(selectors.items()):
        if path in defaulted and not _document_has(document, path):
            continue
        actual = _document_value(document, path)
        if actual != expected or (isinstance(expected, bool) and type(actual) is not bool):
            literal = json.dumps(expected, separators=(",", ":"), ensure_ascii=False)
            raise ResolutionFailed(
                "catalog_parameter_invalid", status_code=400, rule="platform", detail={
                    "error": "catalog_parameter_invalid",
                    "endpoint_id": ep["id"],
                    "parameter": f"body.{path}",
                    "expected": expected,
                    "message": (
                        f"{ep['id']} fixes body.{path} to {literal}; "
                        "use the required value for a platform call"
                    ),
                },
            )


def _managed_values(ep: dict, rule: dict, query: QueryValues, body: bytes, headers) -> list[str]:
    locator = rule.get("id") or {}
    where = locator.get("in")
    name = str(locator.get("name") or locator.get("path") or "")
    value: object = None
    if where in ("pathParams", "queryParams"):
        found = [item for key, item in query.items if key == name]
        value = found if locator.get("many") else (found[-1] if found else None)
    elif where == "body":
        value = _document_value(_request_body_document(ep, body, headers), name)
    if value in (None, "") and locator.get("optional"):
        return []
    values = value if isinstance(value, list) else [value]
    if (not values or any(not isinstance(item, str) or not item.strip() for item in values)
            or (not locator.get("many") and len(values) != 1)):
        raise ResolutionFailed(
            "catalog_parameter_invalid", status_code=400, rule="required", detail={
                "error": "catalog_parameter_invalid", "endpoint_id": ep["id"],
                "parameter": f"{where}.{name}",
                "message": f"{ep['id']} requires a valid managed resource id",
            },
        )
    return [item.strip() for item in values]


async def _enforce_platform_managed_ownership(
    ep: dict, query: QueryValues, body: bytes, headers, caller: Caller, db: AsyncSession,
) -> tuple[tuple[str, ...], tuple[str | None, ...]]:
    """(public ids looked up on any account, key slots of the org's own resources acted on)."""
    rule = ep.get("managed_resource") or {}
    operation = rule.get("operation")
    if not rule or operation == "create":
        return (), ()
    values = _managed_values(ep, rule, query, body, headers)
    public_ids: list[str] = []
    owners: list[str | None] = []
    for upstream_id in values:
        row = await provider_resources.owned(
            db, caller.org_id, ep["provider"], str(rule.get("kind") or ""), upstream_id,
            include_deleted=operation == "delete",
        )
        if row is not None:
            owners.append(row.key_slot)
            continue
        # A resource assigned to another org (or tombstoned by this one) is private even when the
        # provider also has a public catalog. Deny it locally; never ask the shared account about a
        # cross-tenant id. Only ids absent from treg's durable ownership table may be public.
        if await provider_resources.assigned(
                db, ep["provider"], str(rule.get("kind") or ""), upstream_id) is not None:
            raise ResolutionFailed(
                "provider_resource_not_owned", status_code=403,
                detail={"error": "provider_resource_not_owned",
                        "message": "resource is not owned by this organization"},
            )
        if rule.get("public_lookup"):
            public_ids.append(upstream_id)
            continue
        raise ResolutionFailed(
            "provider_resource_not_owned", status_code=403,
            detail={"error": "provider_resource_not_owned",
                    "message": "resource is not owned by this organization"},
        )
    return tuple(public_ids), tuple(owners)


def _async_resource_refs(ep: dict) -> list[tuple[str, dict]]:
    """How this utility is referenced by effective async descriptors in the live catalog."""
    refs: list[tuple[str, dict]] = []
    for candidate in catalog_store.load().endpoints:
        if candidate.get("provider") != ep.get("provider"):
            continue
        descriptor = candidate.get("async") or {}
        poll = descriptor.get("poll") or {}
        if poll.get("endpoint") == ep.get("id") and isinstance(poll.get("param"), dict):
            refs.append(("poll", poll["param"]))
        result = descriptor.get("result") or {}
        if result.get("fetch") == ep.get("id") and isinstance(result.get("fetch_param"), dict):
            refs.append(("fetch", result["fetch_param"]))
    return refs


def _one_resource_value(ep: dict, query: QueryValues, refs: list[tuple[str, dict]],
                        body: bytes = b"") -> str:
    supplied: list[str] = []
    # Every task object must name the resource: a DataForSEO on-page reader takes `[{"id": ...}]`,
    # and a second element naming another team's crawl must not ride along on an owned first one.
    tasks = _strict_json_task_objects(body, ep["id"]) if body else [{}]
    for _, param in refs:
        name = str(param.get("name") or "")
        if param.get("in") == "body":
            for document in tasks:
                value = document.get(name)
                if isinstance(value, (str, int, float)) and not isinstance(value, bool):
                    supplied.append(str(value))
                elif len(tasks) > 1:
                    supplied.append("")  # an element without the id makes the request ambiguous
        else:
            supplied.extend(value for key, value in query.items if key == name)
    values = set(supplied)
    if len(values) != 1:
        fields = dict.fromkeys(f"{param.get('in') or 'queryParams'}.{param['name']}" for _, param in refs)
        raise ResolutionFailed(
            "catalog_parameter_invalid", status_code=400,
            rule="repeat" if values else "required",
            detail=f"{ep['id']} requires exactly one unambiguous async resource id in " + " or ".join(fields),
        )
    return values.pop()


def _descriptor_ref(descriptor: dict, kind: str) -> tuple[str, dict]:
    if kind == "poll":
        rule = descriptor.get("poll") or {}
        return str(rule.get("endpoint") or ""), rule.get("param") or {}
    rule = descriptor.get("result") or {}
    return str(rule.get("fetch") or ""), rule.get("fetch_param") or {}


def _required_resource(ep: dict, query: QueryValues, body: bytes) -> dict:
    """The row's `resource_ownership.requires`; an `optional` one binds only a request that sends its
    parameter (the cursor of a next page, which a first page has none of)."""
    required = (ep.get("resource_ownership") or {}).get("requires") or {}
    if not required.get("optional"):
        return required
    name = required["param"]
    if required.get("in") == "body":
        sent = bool(body) and any(name in document for document in _strict_json_task_objects(body, ep["id"]))
    else:
        sent = any(key == name for key, _ in query.items)
    return required if sent else {}


async def _enforce_platform_async_ownership(
    ep: dict, query: QueryValues, body: bytes, caller: Caller, db: AsyncSession,
) -> tuple[str | None, tuple[str | None, ...], str | None]:
    """Authorize shared-key task/result utilities through the caller org's durable submission.
    Returns (the owning submission when this is its poll, the key slot of the row that authorized
    the call; empty when nothing had to, the call that started the job this reads, when known)."""
    cat = catalog_store.load()
    required = _required_resource(ep, query, body)
    resource_slot: tuple[str | None, ...] = ()  # (the owning row's key slot,) when it exists
    source = None
    if required:
        value = _one_resource_value(
            ep, query,
            [("resource", {"name": required.get("param"), "in": required.get("in")})],
            body,
        )
        found = (await db.execute(select(AsyncResourceRecord.key_slot, AsyncResourceRecord.source_call_id).where(
            AsyncResourceRecord.org_id == caller.org_id,
            *pinned_tag_predicates(AsyncResourceRecord.tags, caller.membership.pinned_tags),
            AsyncResourceRecord.provider == ep["provider"],
            AsyncResourceRecord.resource_kind.in_(cat.kinds_recorded_as(str(required.get("kind") or ""))),
            AsyncResourceRecord.resource_id == value,
        ))).first()
        if found is not None:
            resource_slot, source = (found[0],), found[1]

    refs = _async_resource_refs(ep)
    if not refs:
        if required and not resource_slot:
            raise _async_resource_denied(caller)
        return None, resource_slot, source
    value = _one_resource_value(ep, query, refs, body)
    candidates = (await db.execute(select(AsyncTaskRecord).where(
        AsyncTaskRecord.org_id == caller.org_id,
        *pinned_tag_predicates(AsyncTaskRecord.tags, caller.membership.pinned_tags),
        AsyncTaskRecord.provider == ep["provider"],
        or_(AsyncTaskRecord.task_id == value, AsyncTaskRecord.result_id == value),
    ))).scalars().all()
    for row in candidates:
        for kind, current_param in refs:
            endpoint_id, frozen_param = _descriptor_ref(row.descriptor or {}, kind)
            if cat.id_of(endpoint_id) != ep["id"] or frozen_param != current_param:
                continue
            if kind == "poll" and row.task_id == value:
                return row.call_id, (row.key_slot, *resource_slot), row.call_id
            if kind == "fetch":
                result = (row.descriptor or {}).get("result") or {}
                same_as_task = (
                    row.task_id == value
                    and (result.get("fetch_param") or {}).get("value_from")
                    == (row.descriptor or {}).get("id_from")
                )
                if row.result_id == value or same_as_task:
                    return None, (row.key_slot, *resource_slot), row.call_id
    if resource_slot:
        return None, resource_slot, source
    raise _async_resource_denied(caller)


async def _job_endpoint(call_id: str, db: AsyncSession) -> str | None:
    """The catalog row of the call that started a job, from treg's own records of that call."""
    for column, key in ((AsyncTaskRecord.endpoint_id, AsyncTaskRecord.call_id),
                        (CallTask.endpoint_id, CallTask.call_id)):
        found = (await db.execute(select(column).where(key == call_id))).scalar_one_or_none()
        if found:
            return found
    return None


async def _enforce_end_user_job(ep: dict, query: QueryValues, body: bytes, org_id: int,
                                end_user_id: int, db: AsyncSession) -> None:
    """An end user reads only a job, task or result that an earlier answer gave to them, whichever
    key the call runs on."""
    required = _required_resource(ep, query, body)
    refs = _async_resource_refs(ep)
    if not required and not refs:
        return
    named = [("resource", {"name": required["param"], "in": required.get("in")})] if required else []
    value = _one_resource_value(ep, query, refs + named, body)
    current = {f"{kind}:{ep['id']}" for kind, _ in refs} | ({required["kind"]} if required else set())
    kinds = {recorded for kind in current for recorded in catalog_store.load().kinds_recorded_as(kind)}
    found = (await db.execute(select(EndUserJob.id).where(
        EndUserJob.org_id == org_id, EndUserJob.end_user_id == end_user_id,
        EndUserJob.provider == ep["provider"],
        or_(and_(EndUserJob.kind.in_(kinds), EndUserJob.resource_id == value),
            # The worker may finish a task no one polled: its result belongs to whoever started it.
            and_(EndUserJob.kind.startswith("poll:"), EndUserJob.resource_id.in_(
                select(AsyncTaskRecord.task_id).where(
                    AsyncTaskRecord.org_id == org_id, AsyncTaskRecord.provider == ep["provider"],
                    AsyncTaskRecord.result_id == value)))),
    ).limit(1))).first()
    if found is None:
        raise ResolutionFailed("async_resource_not_owned", status_code=404, detail={
            "error": "async_resource_not_owned",
            "message": "this end user did not start the job or result with this id"})


def _async_resource_denied(caller: Caller) -> ResolutionFailed:
    return ResolutionFailed(
        "async_resource_not_owned",
        status_code=404 if caller.membership.pinned_tags else 403, detail={
            "error": "async_resource_not_owned",
            "message": "this async task or result is not available to the current team",
        },
    )


async def capability_pins(org_id: int | None, db: AsyncSession) -> tuple[tuple[str, str], ...]:
    """The team's pins as (capability, provider), the oldest pin of a capability first."""
    if org_id is None:
        return ()
    rows = (await db.execute(select(CapabilityPin.capability, CapabilityPin.provider).where(
        CapabilityPin.org_id == org_id).order_by(CapabilityPin.id))).all()
    return tuple((capability, provider) for capability, provider in rows)


def pin_for(capability: str | None, pins: Iterable[tuple[str, str]]) -> str | None:
    """The provider the team's `pins` name for `capability`, the oldest pin first; None when none does."""
    return next((provider for pinned, provider in pins if pinned == capability), None)


def pinned_away(ep: dict, pins: Iterable[tuple[str, str]]) -> bool:
    """Whether the team's `pins` refuse a call to `ep`: they name another provider for its capability."""
    pinned = pin_for(ep.get("capability"), pins) if ep.get("capability") else None
    return pinned is not None and pinned != ep["provider"]


async def _enforce_capability_pin(ep: dict, caller: Caller, db: AsyncSession,
                                  pins: tuple[tuple[str, str], ...] | None = None, source: str = "") -> bool:
    """Refuse a catalog call that goes around the team's pin for that capability.

    A pin is a decision the team already made ("for finding work emails we use Hunter"), so the
    answer names the endpoint they DO use — an agent that gets told "no" without being told "use
    this instead" will simply try the next provider and be refused again.

    Enforced here rather than in the client so it does not depend on the caller's goodwill, and
    before anything is reserved, so a refusal never has to un-hold money. `pins` already read (a
    sponsored call's, `SponsoredCall.pins`) are used instead of a lookup, and the refusal then says
    when the pinned endpoint can itself be called with `:free` by a team whose source is `source`."""
    cap = ep.get("capability")
    if not cap or caller.org_id is None:
        return False
    if pins is None:
        pin = (await db.execute(select(CapabilityPin).where(
            CapabilityPin.org_id == caller.org_id,
            CapabilityPin.capability == cap).order_by(CapabilityPin.id))).scalars().first()
        pinned = pin.provider if pin is not None else None
    else:
        pinned = pin_for(cap, pins)
    if pinned is None or pinned == ep["provider"]:
        return pinned is not None
    cat = catalog_store.load()
    # Suggest the OBVIOUS endpoint, not merely the first one in file order: `core` is the curated
    # route for a job, `extended` is the bulk-ingested long tail. Suggesting
    # `tikhub.tiktok-analytics-fetch-creator-info-and-milestones` when `tikhub.tiktok.user.profile`
    # exists reads as a broken suggestion and sends the caller somewhere they did not ask to go.
    mine = [e for e in cat.for_capability(cap) if e["provider"] == pinned]
    mine.sort(key=lambda e: ((e.get("tier") or "") != "core", not cat.platform_eligible(e), e["id"]))
    alt = mine[0]["id"] if mine else None
    if alt and pins is not None and extension_policy.registry.sponsor_pool_for(alt, source=source) is not None:
        advice = f": call {alt}:free instead, or {alt} at its price"
    else:
        advice = f" — call {alt} instead" if alt else ""
    raise ResolutionFailed(
        "capability_pinned", status_code=403, detail={
            "error": "capability_pinned",
            "message": (f"this team uses {pinned!r} for {cap!r}" + advice
                        + f". An admin can change it: treg org unpin {cap}"),
            "capability": cap, "pinned_provider": pinned, "use_endpoint": alt,
        })


async def _provider_tool_grant(
    service: str, methods: tuple[str, ...], caller: Caller, db: AsyncSession,
    endpoint: dict | None = None, *, credentials: CatalogCredentials | None = None,
) -> tuple[Tool, Secret, str] | None:
    """Resolve a named catalog endpoint by provider and grant identity, not only by host.

    This is the generic fix for providers that share one upstream host. It stays in catalog-call
    resolution; the faithful relay still receives one resolved tool and knows no provider rules.
    """
    if credentials is not None:
        tools = credentials.tools
        secrets = [secret for secret in credentials.secrets.values() if secret.provider == service]
    else:
        tools = (await db.execute(select(Tool).where(Tool.org_id == caller.org_id))).scalars().all()
        secrets = (await db.execute(select_team_secrets().where(
            Secret.org_id == caller.org_id, Secret.provider == service,
        ))).scalars().all()
    secrets_by_id = {secret.id: secret for secret in secrets}
    provider = oauth_providers.get(service)
    connection_names = {
        item.name: item.connection_name for item in (provider.authorization_methods if provider else ())
    }
    matches: list[tuple[bool, int, bool, int, Tool, Secret, str]] = []
    denied = False
    for tool in tools:
        for binding in tool.bindings or []:
            sid = binding.get("secret_id")
            if sid is None:
                continue
            secret = secrets_by_id.get(sid)
            if secret is None:
                continue
            method = _authorization_method(secret)
            if method not in methods:
                continue
            if not access_policy.tool_usable(caller, tool):
                denied = True
                continue
            priority = methods.index(method)
            exact = tool.name == connection_names.get(method, service)
            authorization = (
                connection_authorization.method_spec(provider, method) if provider else None
            )
            required = (
                connection_authorization.required_scopes(endpoint, authorization)
                if endpoint else []
            )
            granted = set(secret.granted_scopes.split())
            scope_gap = any(scope not in granted for scope in required)
            matches.append(
                (scope_gap, priority, not exact, -(secret.id or 0), tool, secret, method)
            )
    if not matches:
        if denied:
            raise ResolutionFailed(
                "tool_access_denied", status_code=403,
                detail=f"a {service} authorization exists, but you do not have access to its tool",
            )
        return None
    matches.sort(key=lambda item: item[:4])
    _, _, _, _, tool, secret, method = matches[0]
    return tool, secret, method


def _authorization_error(
    ep: dict, method: str, *, code: str, explanation: str, scopes: list[str], authorization=None,
) -> ResolutionFailed:
    provider = oauth_providers.get(ep["provider"])
    capability = (
        connection_authorization.connect_capability(provider, ep, authorization)
        if provider else str(ep.get("authorization_capability") or "")
    )
    command = f"treg connections connect --provider {ep['provider']}"
    if capability:
        command += f" --capability {capability}"
    return ResolutionFailed("authorization_required", status_code=428, detail={
        "error": code,
        "provider": ep["provider"],
        "endpoint_id": ep["id"],
        "required_authorization_method": method,
        "required_capability": capability,
        "required_scopes": scopes,
        "message": explanation,
        "cli_command": command,
        "dashboard_action": {
            "label": connection_authorization.action_label(authorization, capability),
            "url": "/app#connections",
        },
    })


def _preflight_authorization(ep: dict, secret: Secret, method: str, authorization=None) -> None:
    required = connection_authorization.required_scopes(ep, authorization)
    if _credential_expired(secret):
        raise _authorization_error(
            ep, method, code="authorization_expired",
            explanation=f"The {method} authorization has expired. A human must authorize it again.",
            scopes=required, authorization=authorization,
        )
    missing = [scope for scope in required if scope not in secret.granted_scopes.split()]
    if missing:
        raise _authorization_error(
            ep, method, code="authorization_scope_required",
            explanation="The connected authorization does not include every permission that this tool requires.",
            scopes=missing, authorization=authorization,
        )
    if ep.get("required_resource") and not secret.resource_ref:
        raise _authorization_error(
            ep, method, code="authorization_resource_required",
            explanation=(
                authorization.missing_message
                if authorization and authorization.missing_message else
                "No usable account is selected for this authorization."
            ),
            scopes=required, authorization=authorization,
        )


def _credential_expired(secret: Secret) -> bool:
    return expiry_state(secret.expires_at, False) == "expired" and not oauth.secret_is_refreshable(secret)


def _catalog_provider_profile(ep: dict, provider):
    endpoint_host = str(ep.get("host") or "").strip().lower()
    if endpoint_host and provider.catalog_targets:
        try:
            return provider.profile_for_catalog_host(endpoint_host)
        except ValueError as exc:
            service = ep["provider"]
            raise ResolutionFailed(
                "injection_failed", status_code=502,
                detail=f"{ep['id']} declares an upstream host that is not approved for {service}",
            ) from exc
    return provider


@dataclass(frozen=True)
class Pricing:
    """What a catalog call reserves and how its hold will settle, in RAW micro-USD. `terms` is a
    v2 row's frozen cost terms (`call.cost`), None for a row in today's spelling. `worst_case_micro`
    is the row's declared worst case (`cost.worst_case`, `settle.worst_case`), 0 without one: the
    hold covers it, while a missing figure still settles at the estimate."""

    estimate_micro: int
    unit_micro: int
    reported_charge_unit_micro: int
    settlement_basis: dict
    request_data: dict
    terms: dict | None = None
    worst_case_micro: int = 0


def price_call(ep: dict, query: QueryValues, body: bytes, consumed: set[str]) -> Pricing:
    """Price one catalog call from the caller's query (path params included, named by `consumed`)
    and body, with the catalog of this checkout. Pure: no session, no network. A v2 row refuses a
    request its pricing cannot read (`call.cost.require_request`) here, on every tier."""
    cat = catalog_store.load()
    service = ep["provider"]
    if schema.is_v2(ep):
        request_data = settlement_basis.request_evidence(query.multi_items(), body, path_names=consumed)
        call_cost.require_request(ep, request_data)
        hold, unit, credit, terms = call_cost.price(ep, cat, request_data)
        return Pricing(estimate_micro=hold, unit_micro=unit, reported_charge_unit_micro=credit,
                       settlement_basis=call_cost.basis(cat, ep, hold, terminal=bool(ep.get("async"))),
                       request_data=request_data, terms=terms,
                       worst_case_micro=call_cost.worst_case_micro(ep, cat))
    raw_cost = {k: v for k, v in (ep.get("cost") or {}).items() if k != "table_default"}
    cv = cat.cost_view(raw_cost, service) if raw_cost else None
    info_est, info_unit = _marketplace_pricing(service, ep["id"], cv, query, body)
    request_data = settlement_basis.request_evidence(
        query.multi_items(), body, path_names=consumed)
    unit_view = cat.cost_view({**raw_cost, "value": 1, "per": 1}, service) if raw_cost else None
    own_key_only = not cat.platform_eligible(ep)
    unit_micro = _rate_micro(unit_view.get("usd") if unit_view else None, own_key_only=own_key_only)
    usage_unit_micro = None
    usage_unit = str((raw_cost.get("usage") or {}).get("unit") or "")
    if usage_unit == "credit":
        # One provider credit in micro-USD, from fx.yaml; the validator guarantees the entry.
        usage_unit_micro = _usd_to_micro(cat.credit_rates.get(service))
    elif usage_unit and usage_unit != "usd":
        # Freeze a provider-native meter just like a credit rate so a later rate-card edit cannot
        # re-price a task already in flight.
        usage_unit_micro = _usd_to_micro(cat.unit_rates.get(service, {}).get(usage_unit))
    reported_charge_unit_micro = 0
    if raw_cost.get("currency") == "credit" or \
            (raw_cost.get("reported_charge") or {}).get("unit") == "credit":
        # Freeze one provider credit's replacement cost so a later fx edit cannot re-price a call
        # already in flight. USD reported charges use their fixed micro-USD conversion directly.
        # Body-reported credit counts (datagma, scrubby) settle against this, never against
        # `unit_micro`, which is a whole call on a per_success row.
        reported_charge_unit_micro = _rate_micro(cat.credit_rates.get(service), own_key_only=own_key_only)
    basis = settlement_basis.derive_basis(
        raw_cost, request=request_data, input_schema=ep.get("input") or {},
        unit_micro=unit_micro, terminal=bool(ep.get("async")),
        response_estimate_micro=info_est, usage_unit_micro=usage_unit_micro,
    )
    # A table computes the request-specific hold even when the response's generic reported charge
    # will decide settlement. Do not leave `estimate_micro` at the table's fallback ceiling.
    if raw_cost.get("table") or basis.get("amount", {}).get("kind") == "usage":
        info_est = int(basis["reserve_micro"])
    if service == "octen" and ep["id"] in _OCTEN_ENDPOINTS:
        basis = {
            "when": "response", "amount": {"kind": "observed"},
            "fallback_micro": info_est, "reserve_micro": info_est,
            "octen_rates_micro": _octen_rates_or_fail(ep["id"], cv),
        }
    if service == "enrichlayer" and raw_cost.get("enrichlayer"):
        basis = {
            "when": "response", "amount": {"kind": "observed"},
            "fallback_micro": info_est, "reserve_micro": info_est,
            "enrichlayer_rule": raw_cost["enrichlayer"],
            "enrichlayer_unit_micro": info_unit,
        }
    worst = raw_cost.get("worst_case")
    return Pricing(
        estimate_micro=info_est, unit_micro=info_unit,
        reported_charge_unit_micro=reported_charge_unit_micro,
        settlement_basis=basis, request_data=request_data,
        worst_case_micro=settlement_basis.ceil_micro(float(worst), unit_micro)
        if worst is not None and unit_micro > 0 else 0,
    )


async def _resolve_marketplace_call(ep: dict, *, log_would_refuse: bool = True,
                                    **resolution) -> MarketplaceCall:
    """Resolve a catalog call (`_resolve_catalog_tier`). In log mode (`TREG_PARAM_CHECK`) a call
    the check would refuse is relayed as before and logged once, naming the parameter refuse mode
    would name, with the tier the call resolved to (`none` when it did not resolve); a routed
    child's own check is not logged, its plan already wrote the line."""
    would: list[tuple[str, str]] = []
    tier = "none"
    try:
        call = await _resolve_catalog_tier(ep, would=would, **resolution)
        tier = call.tier
        return call
    finally:
        for parameter, rule in would if log_would_refuse else ():
            would_refuse(ep["id"], parameter, rule, tier, "catalog")


async def _resolve_catalog_tier(
    ep: dict, *, method: str, query: QueryValues, has_body: bool,
    read_body: Callable[[], Awaitable[bytes]], caller: Caller, db: AsyncSession,
    resolve_call: Callable[[str, Caller, AsyncSession], Awaitable[ResolvedTarget]],
    would: list[tuple[str, str]],
    request_headers=None,
    authorization_method: str = "",
    skip_own_key: bool = False,
    end_user: tuple[int, str] | None = None,
    sponsored: bool = False,
    capability_pin: bool = True,
    capability_pins: tuple[tuple[str, str], ...] | None = None,
    sponsor_source: str = "",
) -> MarketplaceCall:
    """Resolve a catalog call, selecting an explicit OAuth grant before host matching.
    `skip_own_key` (an own-key fallback's child) starts the ladder below both own-key tiers.
    `sponsored` resolves on treg's key or not at all, reading none of the team's tools or
    connections: a sponsored call never runs on the team's own credential. `capability_pin` is
    whether the team's pins apply (`controls.TABLE`); `capability_pins`, when given, are those pins
    already read, and `sponsor_source` the source of the sponsored call's team.

    Endpoints without authorization metadata retain the normal tool → credential → platform
    ladder. Annotated endpoints select by provider plus grant method. That generic identity avoids
    ambiguous same-host tools without teaching the faithful relay about Instagram or Meta.
    """
    want = (ep.get("method") or "GET").upper()
    if method.upper() != want:
        how = ": send the fields as query parameters, with no body" if want in ("GET", "HEAD", "DELETE") else ""
        raise ResolutionFailed(
            "method_mismatch", status_code=400,
            detail=f"{ep['id']} is {want}{how} — add --method {want}")
    _enforce_catalog_query(ep, query, has_body)
    capability_pinned = (await _enforce_capability_pin(ep, caller, db, capability_pins, sponsor_source)
                         if capability_pin else False)
    _enforce_catalog_status(ep)
    service = ep["provider"]
    provider = oauth_providers.get(service)
    if provider is None or not provider.base_url:
        raise ResolutionFailed(
            "injection_failed", status_code=502,
            detail=f"{ep['id']} is cataloged but {service!r} isn't proxy-callable yet")
    # A form-only upstream answers a JSON body with an opaque 415; refuse it here with the fix
    # instead. Nothing is rewritten, and a row whose upstream also takes JSON declares `json`.
    if (has_body and (ep.get("input") or {}).get("bodyType") == "form"
            and "json" in _request_headers(request_headers).get("content-type", "").lower()):
        raise ResolutionFailed(
            "catalog_parameter_invalid", status_code=400, parameter="body", rule="type",
            detail=f"{ep['id']} takes an application/x-www-form-urlencoded body, not JSON: send "
                   "the same fields as key=value&key=value with that Content-Type")

    try:
        methods = connection_authorization.select_endpoint_methods(
            ep, authorization_method,
        )
    except ValueError as exc:
        raise ResolutionFailed(
            "catalog_parameter_invalid", status_code=400, rule="authorization_method",
            detail=str(exc),
        ) from None
    if sponsored and anonymous_served(ep) is None and sponsored_refusal(ep) is not None:
        raise _sponsored_unserved(ep, capability_pinned=capability_pinned)
    chosen_tool: Tool | None = None
    chosen_secret: Secret | None = None
    chosen_method = ""
    # An end user's call to an account provider runs on that end user's connection or not at all:
    # never the team's tool, the team's connection, or a key of treg's.
    as_end_user = end_user is not None and provider.auth_kind == "oauth"
    if end_user is not None and end_user_rules.reads_team_account(ep, provider.auth_kind):
        raise AuthorizationFailed("end_user_own_account", status_code=403, detail={
            "error": "end_user_own_account", "endpoint_id": ep["id"],
            "message": (f"{ep['id']} works on the team's own {provider.display_name} account, so it cannot "
                        "run for an end user; call it without X-Treg-End-User to use the team's account")})
    if (methods or as_end_user) and skip_own_key:
        # Only the team's own grant (or its end user's) can serve this call; treg's key has nothing to add.
        raise ResolutionFailed("authorization_required", status_code=403,
                               detail=f"{ep['id']} is served only on the team's own authorization")
    if as_end_user:
        if off := end_user_rules.provider_off(
                service, caller.org.end_user_providers, get_settings().end_user_paused_set,
                caller.org.end_user_providers_off):
            raise AuthorizationFailed("end_user_provider_off", status_code=403, detail={
                "error": "end_user_provider_off", "provider": service, "message": off})
        chosen_secret = await end_user_secret(service, caller.org_id, end_user[0], db, methods)
        if chosen_secret is None:
            raise end_user_not_connected(end_user[1], provider.display_name)
        chosen_method = _authorization_method(chosen_secret)
        authorization = connection_authorization.method_spec(provider, chosen_method)
        _preflight_authorization(ep, chosen_secret, chosen_method, authorization)
        provider = provider.profile_for_authorization(chosen_method)
    elif methods:
        authorization = None
        grant = await _provider_tool_grant(service, methods, caller, db, endpoint=ep)
        if grant is not None:
            chosen_tool, chosen_secret, chosen_method = grant
        else:
            chosen_secret = await _marketplace_secret(service, caller.org_id, db, methods)
            if chosen_secret is not None:
                chosen_method = _authorization_method(chosen_secret)
        if chosen_secret is None:
            required_method = methods[0]
            authorization = connection_authorization.method_spec(provider, required_method)
            raise _authorization_error(
                ep, required_method, code="authorization_missing",
                explanation=(
                    authorization.missing_message if authorization and authorization.missing_message
                    else f"This tool requires {provider.display_name} authorization."
                ),
                scopes=connection_authorization.required_scopes(ep, authorization),
                authorization=authorization,
            )
        authorization = connection_authorization.method_spec(provider, chosen_method)
        _preflight_authorization(ep, chosen_secret, chosen_method, authorization)
        provider = provider.profile_for_authorization(chosen_method)

    provider = _catalog_provider_profile(ep, provider)

    written, consumed = _marketplace_upstream(ep, provider, query, chosen_method)
    upstream = pathsegment.without_dot_segments(written)
    if refused := _enforce_declared_query(ep, query):
        would.append(refused)
    body = await read_body() if has_body else b""
    if (refused := _enforce_catalog_body(ep, body)) and not would:
        would.append(refused)
    if end_user is not None and not as_end_user:
        await _enforce_end_user_job(ep, query, body, caller.org_id, end_user[0], db)
    phash = _params_hash(ep["id"], query.multi_items(), body)
    # The catalog's estimate travels on EVERY tier - informational on tiers 1/2 (the provider bills
    # the org's own account; Activity shows "estimated") and the reserve amount on tier 4 only
    # (`metered` gates the ledger, so this never charges a balance for an own-key call).
    pricing = price_call(ep, query, body, consumed)
    common = dict(
        upstream=upstream, consumed=consumed, endpoint_id=ep["id"], provider=service,
        capability_pinned=capability_pinned,
        params_hash=phash, cost_type=str((ep.get("cost") or {}).get("type") or ""),
        estimate_micro=pricing.estimate_micro, worst_case_micro=pricing.worst_case_micro,
        # The per-ROW price, carried on every tier (settle only reads it on metered calls):
        # a `per_result` settle that can't count rows can only ever bill the estimate.
        unit_micro=pricing.unit_micro,
        reported_charge_unit_micro=pricing.reported_charge_unit_micro,
        settlement_basis=pricing.settlement_basis, request_data=pricing.request_data,
        cost_terms=pricing.terms,
        kind=str(ep.get("kind") or ""), echoes_credential=ep.get("echoes_credential") is True,
        async_descriptor=ep.get("async"), resource_ownership=ep.get("resource_ownership"),
        managed_resource=ep.get("managed_resource"),
        spooled_evidence=_spool_evidence_paths(ep, ep.get("cost") or {}),
    )
    if chosen_tool is not None:
        return MarketplaceCall(tool=chosen_tool, tier="tool", **common)

    if not methods and not skip_own_key and not as_end_user and not sponsored:
        for candidate in provider.tool_lookup_urls(written):
            try:  # tier 1 - the org registered this provider: their tool, their bindings, their ACLs
                target = await resolve_call(candidate, caller, db)
                return MarketplaceCall(tool=target.tool, tier="tool", **{
                    **common, "upstream": pathsegment.without_dot_segments(target.upstream)})
            except ResolutionFailed as exc:
                if exc.status_code != 404:  # 403 (ACL) / 409 (ambiguous) are real answers, not fall-through
                    raise

    # tier 2. A public provider has nothing to connect, so a team secret that merely shares its name
    # (a vendor's private-API key saved under the provider's name) is not its credential: the keyless relay serves it.
    secret = None if provider.auth_kind == "public" or skip_own_key or sponsored else (
        chosen_secret or await _marketplace_secret(service, caller.org_id, db))
    if secret is not None:
        virtual = Tool(
            org_id=caller.org_id, name=ep["id"], owner=secret.owner,
            base_url=provider.base_url, host=_host_of(provider.base_url),
            bindings=_provider_bindings(provider, secret),
        )
        return MarketplaceCall(tool=virtual, tier="credential", **common)

    # Generic public-upstream fallback. It comes after both own-key tiers, so a team's credential
    # still wins, and before tier 4 because no treg provider credential or money is needed. The
    # empty binding list is the whole behavior: the normal faithful relay sends the caller's
    # request without inventing an Authorization or provider-key header.
    anonymous_cost = _anonymous_offer(ep, caller.org)
    if anonymous_cost is not None:
        _enforce_platform_request(ep, body, request_headers, query)
        virtual = Tool(
            org_id=caller.org_id, name=ep["id"], owner=caller.email,
            base_url=provider.base_url, host=_host_of(provider.base_url), bindings=[],
        )
        return MarketplaceCall(
            tool=virtual, tier="anonymous", **{
                **common, "cost_type": "free", "estimate_micro": 0, "unit_micro": 0,
            },
        )

    # tier 4 — treg's own key, metered against the org's balance. Shadowed by tiers 1 and 2 above:
    # an org that brought its own credential is billed by the provider, not by us. Only a failed
    # own-key call reaches here with them skipped, as a disclosed child (`skip_own_key`).
    cost = _platform_offer(ep, provider, caller.org)
    async_owner_call_id = job_call_id = job_endpoint_id = None
    async_owners: tuple[str | None, ...] = ()
    resource_owners: tuple[str | None, ...] = ()
    if cost is not None:
        _enforce_platform_request(ep, body, request_headers, query)
        _enforce_team_label(ep, caller.org_id, body, request_headers, query)
        _enforce_caller_email(ep, caller.email, body, request_headers, query)
        _enforce_request_quantity(ep, cost, body, query)
        if schema.is_v2(ep):
            call_cost.require_rates(ep, catalog_store.load())
            call_cost.require_rows(ep, pricing.request_data, body)
            call_cost.require_money(ep, catalog_store.load(), pricing.request_data)
            call_cost.require_entities(ep, pricing.request_data)
            call_cost.require_plugin_max(ep, catalog_store.load(), pricing.request_data)
        if service == "contactout":
            # Fixed catalog splits must not silently fall into ContactOut's personal+work default.
            inputs = ep.get("input") or {}
            values = _json_object(body) if body else dict(query.multi_items())
            if ep["id"] == "contactout.people.search.reveal":
                size = values.get("page_size")
                if not isinstance(size, int) or isinstance(size, bool) or not 1 <= size <= 25:
                    raise ResolutionFailed("catalog_parameter_invalid", status_code=400, rule="platform", detail={
                        "error": "catalog_parameter_invalid", "endpoint_id": ep["id"],
                        "parameter": "page_size",
                        "message": "Specify page_size from 1 to 25; each result reserves up to $0.67.",
                    })
            for name, spec in (inputs.get("body") or inputs.get("queryParams") or {}).items():
                if not isinstance(spec, dict) or not spec.get("required") or len(spec.get("enum", [])) != 1:
                    continue
                expected, actual = spec["enum"][0], values.get(name)
                if isinstance(expected, bool) and isinstance(actual, str):
                    actual = actual.lower() == "true" if actual.lower() in ("true", "false") else actual
                if actual != expected:
                    raise ResolutionFailed("catalog_parameter_invalid", status_code=400, rule="fixed", detail={
                        "error": "catalog_parameter_invalid", "endpoint_id": ep["id"],
                        "parameter": name, "expected": expected,
                        "message": f"{ep['id']} requires {name}={expected!r}; use the matching catalog tool.",
                    })
        async_owner_call_id, async_owners, job_call_id = await _enforce_platform_async_ownership(
            ep, query, body, caller, db)
        if job_call_id and ep.get("result_links"):
            job_endpoint_id = await _job_endpoint(job_call_id, db)
        public_resource_ids, resource_owners = await _enforce_platform_managed_ownership(
            ep, query, body, request_headers, caller, db)
    skip_direct = False
    probe_lock_id = None
    key_slot = None
    if cost is not None:
        # None: any of treg's accounts may serve it; the call path picks one before the relay.
        key_slot = keyslots.pinned(service, owners=async_owners + resource_owners, endpoint_id=ep["id"])
    metered = cost is not None and capacity_marks.spends_balance(str(cost.get("type") or "per_call"))
    if cost is not None and (keyslots.exhausted(service, ep["id"], key_slot, metered=metered)
                             if key_slot is not None
                             else keyslots.all_exhausted(service, ep["id"], metered=metered)):
        # treg's own account for this call is known to be out (the call-path lock, or the sweep).
        # Either admits one probe a minute so a recovered account is noticed. Otherwise never
        # relay a call we know will 402: with an enabled overflow route the ladder skips straight
        # to the child cycle; else refuse BEFORE reserve with a typed 503 naming when and what
        # else. With every account out, the probe goes to the first account serving the endpoint.
        key_slot = key_slot or keyslots.probe_slot(service, ep["id"])
        cap_slot = keyslots.capacity_slot(key_slot)
        lock = capacity_view.active_lock(service, ep["id"], cap_slot, metered=metered)
        state = capacity_view.get(service, cap_slot) if lock is None and metered else None
        if lock is not None and capacity_marks.probe_due(lock.key):
            probe_lock_id = lock.lock_id
        elif state is not None and capacity_marks.sweep_probe_due(
                keyslots.capacity_key(service, key_slot), state.observed_at):
            probe_lock_id = capacity_marks.sweep_probe_id(state.observed_at)
        elif (get_settings().overflow_mode == "on" and not caller.org.platform_overflow_disabled
                and not sponsored and overflow_routes_view.for_endpoint(ep["id"])):
            skip_direct = True
        else:
            raise _provider_capacity_unavailable(
                ep, service, capacity_view.exhausted_until(service, ep["id"], cap_slot, metered=metered),
                probing=True, capability_pinned=capability_pinned)
    if cost is not None:
        virtual = Tool(
            org_id=caller.org_id, name=ep["id"], owner=caller.email,
            base_url=provider.base_url, host=_host_of(provider.base_url),
            bindings=keyslots.bindings(service, key_slot, ep["id"]),
        )
        return MarketplaceCall(tool=virtual, tier="platform", skip_direct=skip_direct,
                               async_owner_call_id=async_owner_call_id, job_call_id=job_call_id,
                               job_endpoint_id=job_endpoint_id,
                               public_resource_ids=public_resource_ids,
                               probe_lock_id=probe_lock_id,
                               key_slot=key_slot, sponsored=sponsored, holdless=sponsored, **{
            **common, "cost_type": str(cost.get("type") or "per_call")})
    if sponsored:
        raise _sponsored_unserved(ep, capability_pinned=capability_pinned)
    raise _marketplace_no_credential(service, ep["id"], provider, ep, caller.org)


def _sponsored_unserved(ep: dict, *, capability_pinned: bool) -> ResolutionFailed:
    """A sponsored endpoint treg's own key cannot serve on this deployment: no key for its provider,
    or a row only a team's own authorization serves."""
    return ResolutionFailed("sponsored_unavailable", status_code=503, capability_pinned=capability_pinned, detail={
        "error": "sponsored_unavailable", "endpoint_id": ep["id"],
        "message": (f"{ep['id']} cannot be served as a sponsored call on this deployment right now. "
                    "Call it without :free to pay its normal price.")})


CAPACITY_RETRY_AFTER_S = 60


def _provider_capacity_unavailable(ep: dict, service: str, resets, *,
                                   probing: bool = False, capability_pinned: bool = False) -> ResolutionFailed:
    """The typed floor (plan §4.5): no charge, `resets_at` when known, and the same-capability
    alternatives — treg names them and leaves the choice to the caller."""
    # Say what treg is doing about it before what the caller could do: an agent quotes the first
    # imperative line back to its user, and "use your own key" reads as "your plan lost access".
    # Nothing about the caller's plan or balance changed.
    lines = [f"treg's own {service} account is out of capacity right now — {ep['id']} can't be "
             f"served on treg's key" + (f" until about {resets:%Y-%m-%d %H:%M} UTC" if resets else "")
             + "; nothing about your plan or balance changed and nothing was charged"]
    if probing:
        lines.append("  treg retries the vendor about once a minute and lifts this as soon as it "
                     "answers, so a retry later may succeed")
    lines.extend(_capability_alternatives(ep))
    lines.append(f"  or use your own key: treg secret add {service} --env-var "
                 f"{service.upper().replace('-', '_')}_API_KEY  (own keys are never affected)")
    # Many HTTP clients retry a 503 at once; Retry-After (RFC 9110) asks them to wait.
    retry_after_s = (max(1, math.ceil((resets - utcnow_naive()).total_seconds())) if resets
                     else CAPACITY_RETRY_AFTER_S)
    return ResolutionFailed("provider_capacity", status_code=503, retry_after_s=retry_after_s,
                            capability_pinned=capability_pinned, detail={
        "error": "provider_capacity_unavailable", "provider": service, "endpoint_id": ep["id"],
        "resets_at": resets.isoformat() + "Z" if resets else None,
        "alternatives": [ln.strip() for ln in _capability_alternatives(ep)[1:]],
        "message": "\n".join(lines),
    })


def provider_paused(service: str, endpoint_id: str | None = None) -> ResolutionFailed:
    """This deployment paused `service` (TREG_PAUSED_PROVIDERS): refused before any hold, charge
    or upstream request, on the catalog road and on a connection's own tool alike."""
    detail = oauth_providers.paused_detail(service, endpoint_id)
    ep = catalog_store.load().by_id.get(endpoint_id) if endpoint_id else None
    if ep is not None and ep.get("provider") == service:
        if routed := routed_replacement(ep):
            detail["replacement"] = routed
            detail["message"] += (f" {routed} does the same job on other providers: check "
                                  f"`treg catalog get {routed}` for its inputs, then call it.")
        if alternatives := _capability_alternatives(ep):
            detail["alternatives"] = [line.strip() for line in alternatives[1:]]
    return ResolutionFailed("provider_paused", status_code=503, detail=detail)


def routed_replacement(ep: dict) -> str | None:
    """The routed job (`treg.<capability>`) that can stand in for a direct row treg refuses, or None
    when discovery is off or treg's key can serve none of the job's unpaused children. Read from
    the loaded catalog."""
    if ep.get("kind") == "routed" or not catalog_store.routed_discovery_on():
        return None
    cat = catalog_store.load()
    parent = catalog_store.routed_parent(cat, ep.get("capability"))
    return parent["id"] if parent is not None and _routed_servable(parent, cat) else None


def async_utility(ep: dict) -> bool:
    """A free poll or result fetch that treg authorizes through the caller team's own submission
    (`_enforce_platform_async_ownership`)."""
    required = (ep.get("resource_ownership") or {}).get("requires") or {}
    return bool(required and not required.get("optional") or _async_resource_refs(ep))


def wallet_refusal(ep: dict, *, allow_free: bool = False) -> str:
    """Why treg's own key cannot serve `ep` to a caller that holds no credential of its own, or
    "" when it can for some query. `allow_free` admits a free endpoint. Pure: no session, no
    network."""
    if ep["id"].startswith("treg."):
        return "routed"
    if ep.get("status"):
        return "unavailable"
    provider = oauth_providers.get(ep["provider"])
    if provider is None or not provider.base_url:
        return "unavailable"
    if connection_authorization.endpoint_methods(ep) or not provider.uses_pasted_secret:
        return "needs_connection"
    if oauth_providers.is_paused(ep["provider"]):
        return "paused"
    cat = catalog_store.load()
    cost = cat.cost_view(ep.get("cost"), ep["provider"])
    if ep.get("platform_auth") == "anonymous" or not cost:
        return "free"
    if cost.get("type") == "free" and not allow_free:
        return "free"
    if "usage" in (ep.get("settle") or {}) or "usage" in (cost.get("settle") or {}):
        return "usage_priced"
    if not cat.platform_eligible(ep) or not get_settings().platform_key_for(ep["provider"]):
        return "own_key_only"
    return ""


def platform_quote(ep: dict, query: QueryValues, body: bytes, *,
                   allow_free: bool = False) -> tuple[int, str]:
    """The raw estimate a tier-4 call of `ep` would reserve for this query and body, and "", or
    0 and the reason a caller holding no credential cannot pay for it. The agent-payments
    challenge prices from this, before any team exists
    (docs/context/architecture/agent-payments.md)."""
    if reason := wallet_refusal(ep, allow_free=allow_free):
        return 0, reason
    provider = oauth_providers.get(ep["provider"])
    try:
        _, consumed = _marketplace_upstream(ep, provider, query)
        estimate = price_call(ep, query, body, consumed).estimate_micro
    except ResolutionFailed:
        return 0, "invalid_request"
    return (estimate, "") if estimate > 0 or allow_free else (0, "free")


async def resolve_marketplace_target(
    ep: dict,
    *,
    method: str,
    query: QueryValues,
    has_body: bool,
    read_body: Callable[[], Awaitable[bytes]],
    caller: Caller,
    resolve_call: Callable[[str, Caller, AsyncSession], Awaitable[ResolvedTarget]],
    request_headers=None,
    authorization_method: str = "",
    log_would_refuse: bool = True,
    skip_own_key: bool = False,
    end_user: tuple[int, str] | None = None,
    sponsored: bool = False,
    capability_pin: bool = True,
    capability_pins: tuple[tuple[str, str], ...] | None = None,
    sponsor_source: str = "",
) -> MarketplaceCall:
    if oauth_providers.is_paused(ep.get("provider")):
        raise provider_paused(ep["provider"], ep["id"])
    # The exhausted view is refreshed here - before the resolution session opens, so at most one
    # connection is held at a time, and before any hold exists. Cached 60 s; a stale or empty view
    # never refuses: blocking fires on confirmed signals only.
    await capacity_view.load()
    if get_settings().overflow_mode != "off" and not sponsored:
        await overflow_routes_view.load()  # same discipline: before the session, cached 60 s
    async with session_maker() as db:
        return await _resolve_marketplace_call(
            ep,
            method=method,
            query=query,
            has_body=has_body,
            read_body=read_body,
            caller=caller,
            db=db,
            resolve_call=resolve_call,
            request_headers=request_headers,
            authorization_method=authorization_method,
            log_would_refuse=log_would_refuse,
            skip_own_key=skip_own_key,
            end_user=end_user,
            sponsored=sponsored,
            capability_pin=capability_pin,
            capability_pins=capability_pins,
            sponsor_source=sponsor_source,
        )


def _may_have_body(raw_headers: tuple[tuple[bytes, bytes], ...]) -> bool:
    """Whether this request could carry a body worth hashing. Mirrors proxy._has_body — a GET with no
    content-length must not be awaited for a body it never sends."""
    headers = {name.lower(): value for name, value in raw_headers}
    cl = headers.get(b"content-length", b"").decode("latin-1") or None
    if cl is not None and cl != "0":
        return True
    return "chunked" in headers.get(b"transfer-encoding", b"").decode("latin-1").lower()
