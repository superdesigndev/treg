"""Framework-neutral authorization for a resolved proxied call."""

import json
import logging
from collections.abc import Iterable
from datetime import date
from typing import NamedTuple
from urllib.parse import urlsplit

from sqlmodel import select

from ... import oauth_providers
from ...config import get_settings
from ...domain.catalog import grants, store as catalog_store
from ...domain.catalog.routing.contracts import canonical_identity, split_values
from ...domain.catalog.routing.plan import candidates_for
from ...infra.db import autocommit_connection, session_maker
from ...domain.connections import authorization as connection_authorization
from ...domain.connections import end_users as end_user_rules
from ...domain.governance import access as access_policy
from ...domain.governance import usage as usage_policy
from ...domain.identity.access import Caller
from ...models import HubRun, Tool
from ...timeutil import seconds_to_midnight, utcnow_naive
from . import controls
from .controls import Control, Entry
from .resolve import (QueryValues, _catalog_endpoint_for, _made_on_tregs_account, _resolve_call,
                      catalog_own_target, vendor_path_endpoint)
from .team_config import TeamConfig
from .types import AuthorizationFailed, ResolutionFailed

log = logging.getLogger("treg.call")


async def authorize_call(
    *, caller: Caller, tool: Tool, upstream_url: str, method: str, entry: Entry,
    headers: tuple[tuple[bytes, bytes], ...] = (), query: tuple[tuple[str, str], ...] = (),
    deny_rules: Iterable[access_policy.DenyRuleView] | None = None, team: TeamConfig | None = None,
    endpoint: dict | None = None, tier: str = "tool", route: str | None = None,
) -> date | None:
    """Run the no-money gates in their frozen path, ACL, deny, member-cap order, each where
    `controls.TABLE` has `entry` run it. Returns the UTC day the member's call slot was taken on, or
    None when no slot was taken. `headers` and `query` are the request's own: a method override in
    them is matched by deny rules too. `deny_rules` already read (a sponsored call's) are checked as
    they are, with no session; otherwise `team`, when given, holds them."""
    _check_path(upstream_url)
    if controls.enforces(Control.TOOL_ACCESS, entry):
        check_tool_use(caller, tool, endpoint, tier, route)
    if controls.enforces(Control.DENY_RULES, entry):
        if deny_rules is None and team is not None:
            await team.recheck()
            deny_rules = team.deny_rules_for(caller.membership.user_id)
        await _check_deny(caller, tool, upstream_url, method, headers, query, deny_rules)
    slot_day = None
    # Per-user daily cap; unmetered members skip it.
    if controls.enforces(Control.MEMBER_DAILY_CAP, entry) and caller.membership.daily_call_cap >= 0:
        try:
            async with autocommit_connection() as connection:
                slot_day = await usage_policy.enforce_daily_cap(caller, connection)
        except usage_policy.UsagePolicyError as exc:
            raise AuthorizationFailed(
                "daily_cap_reached", status_code=429, detail=exc.detail) from exc
        except Exception as exc:  # noqa: BLE001 - a courtesy limit fails open (enforce_daily_cap)
            log.warning("daily-cap check failed for membership %s: %s", caller.membership.id, exc)
    return slot_day


async def _check_deny(caller: Caller, tool: Tool, upstream_url: str, method: str,
                      headers: tuple[tuple[bytes, bytes], ...], query: tuple[tuple[str, str], ...],
                      deny_rules: Iterable[access_policy.DenyRuleView] | None) -> None:
    """Policy deny on the RESOLVED upstream, so it sees the real host/path/method whichever shape the
    caller used. The relay never follows redirects, so a blocked host cannot be reached through a
    3xx bounce."""
    overrides = access_policy.method_overrides(headers, query)
    urls = [upstream_url, *oauth_providers.legacy_aliases(upstream_url)]
    try:
        if deny_rules is None:
            async with session_maker() as db:
                deny_rules = await access_policy.caller_deny_rules(caller, db)
        for url in urls:
            access_policy.check_deny(deny_rules, url, method, tool.project_id, overrides=overrides)
    except access_policy.AccessPolicyError as exc:
        raise AuthorizationFailed("policy_denied", status_code=403, detail=exc.detail) from exc


def _check_path(upstream_url: str) -> None:
    if access_policy.has_dot_segment(urlsplit(upstream_url).path):
        raise AuthorizationFailed(
            "invalid_target", status_code=400,
            detail="the upstream path has a dot segment (`.` or `..`, in any encoding), which treg "
                   "does not relay: the upstream would resolve it to another path than the one asked for")


def catalog_exclusion(caller: Caller, endpoint: dict) -> str | None:
    if access_policy.restricted(caller) and grants.excluded(catalog_store.load(), endpoint, caller.membership.tool_access):
        return f"your team has excluded {endpoint['id']!r} from your catalog access."
    return None


def catalog_denial(caller: Caller, endpoint: dict, tier: str, route: str | None = None) -> str | None:
    """The reason a virtual catalog tool is denied. Own tools use their name and project instead."""
    if not access_policy.restricted(caller):
        return None
    endpoint_id = endpoint["id"]
    if tier == "credential":
        return access_policy.credential_denial(endpoint_id)
    if detail := catalog_exclusion(caller, endpoint):
        return detail
    cat = catalog_store.load()
    access = caller.membership.tool_access
    if grants.names_of(cat, endpoint_id).isdisjoint(access) and grants.openers_of(cat, endpoint, route).isdisjoint(access):
        return f"you don't have access to the tool {endpoint_id!r} in this team. Ask an admin to grant {endpoint_id!r}."
    return None


def check_tool_use(caller: Caller, tool: Tool, endpoint: dict | None = None,
                   tier: str = "tool", route: str | None = None) -> None:
    if tier != "tool":
        if detail := catalog_denial(caller, endpoint, tier, route):
            raise AuthorizationFailed("tool_access_denied", status_code=403, detail=detail)
        return
    try:
        access_policy.require_tool_use(caller, tool)
    except access_policy.AccessPolicyError as exc:
        raise AuthorizationFailed("tool_access_denied", status_code=403, detail=exc.detail) from exc


def _routed_probe_queries(cat, ep: dict, endpoints: list[dict | None],
                          request_body: bytes, query: tuple) -> dict[str, QueryValues]:
    """Derive each served child's mapped query/path params from the routed request."""
    contract = cat.contracts.get(ep.get("capability") or "")
    if contract is None:
        return {}
    given: dict = {}
    if request_body:
        try:
            parsed = json.loads(request_body)
            if isinstance(parsed, dict):
                given = parsed
        except (ValueError, UnicodeDecodeError):
            return {}
    elif query:
        given = dict(query)
    if not given:
        return {}
    identity, variant = canonical_identity(contract, given)
    if variant is None:
        return {}
    identity = split_values(contract, identity)
    valid = [e for e in endpoints if e is not None]
    raw, _ = candidates_for(contract, valid, cat.adapters, identity)
    mapped: dict[str, QueryValues] = {}
    for e, ad, v in raw:
        try:
            child_query, _ = ad.to_upstream(identity, v)
            mapped[e["id"]] = QueryValues(tuple(child_query.items()))
        except Exception:  # noqa: BLE001
            continue
    return mapped


def _routed_contributors(meta: dict) -> list[str]:
    """Every catalog endpoint whose answer contributed to a saved routed envelope."""
    seen: list[str] = []

    def add(value) -> None:
        if isinstance(value, str) and value and value not in seen:
            seen.append(value)

    for item in meta.get("merged_from") or ():
        add(item)
    if not seen:
        add(meta.get("served_by"))
    if not seen:
        for item in meta.get("tried") or ():
            if isinstance(item, dict):
                add(item.get("endpoint_id"))
    for aux in (meta.get("verification"), meta.get("upgrade"), meta.get("kept")):
        if isinstance(aux, dict):
            add(aux.get("served_by"))
            if isinstance(aux.get("verification"), dict):
                add(aux["verification"].get("served_by"))
    confirmed_by = (
        meta["confirmation"].get("confirmed_by")
        if isinstance(meta.get("confirmation"), dict) else None
    )
    for item in meta.get("tried") or ():
        if not isinstance(item, dict):
            continue
        if confirmed_by and item.get("provider") == confirmed_by:
            add(item.get("endpoint_id"))
        if isinstance(item.get("verification"), dict):
            add(item["verification"].get("served_by"))
    return seen


class _HubStep(NamedTuple):
    call: str
    metered: bool
    params: tuple[tuple[str, str], ...] = ()
    catalog_children: tuple[str, ...] | None = None


async def _hub_executed_steps(db, hub_row, caller: Caller, doc: dict) -> list[_HubStep] | None:
    """Executed steps from a saved hub run, or None to fall back to the manifest."""
    detail = doc.get("detail") if isinstance(doc.get("detail"), dict) else {}
    run_id = doc.get("run_id") or detail.get("run_id")

    def _entry_metered(entry: dict) -> bool:
        return entry.get("key") == "treg" or int(entry.get("cost_micro") or 0) > 0

    if isinstance(run_id, str) and run_id:
        run_trace = (await db.execute(
            select(HubRun.trace).where(
                HubRun.run_id == run_id,
                HubRun.caller_org_id == caller.org_id,
                HubRun.tool_id == hub_row.tool_id,
                HubRun.version == hub_row.version,
            )
        )).scalar_one_or_none()
        if isinstance(run_trace, list):
            seen: list[_HubStep] = []
            for entry in run_trace:
                if (not isinstance(entry, dict)
                        or entry.get("outcome") in ("skipped", "charged")
                        or not isinstance(entry.get("call"), str) or not entry["call"]):
                    continue
                raw_params = entry.get("path_params")
                params = (tuple(sorted((str(k), str(v)) for k, v in raw_params.items()))
                          if isinstance(raw_params, dict) else ())
                children = entry.get("catalog_children")
                item = _HubStep(entry["call"], _entry_metered(entry), params,
                                tuple(children) if isinstance(children, list) else None)
                if item not in seen:
                    seen.append(item)
            return seen
    public_trace = doc.get("trace") if isinstance(doc.get("trace"), list) else detail.get("trace")
    steps = (hub_row.manifest or {}).get("steps")
    if isinstance(public_trace, list) and isinstance(steps, list):
        by_name = {
            s["name"]: s["call"] for s in steps
            if isinstance(s, dict) and isinstance(s.get("name"), str) and isinstance(s.get("call"), str)
        }
        executed: list[_HubStep] = []
        for entry in public_trace:
            if not isinstance(entry, dict) or entry.get("outcome") in ("skipped", "charged"):
                continue
            call = by_name.get(entry.get("name"))
            if not call:
                return None
            item = _HubStep(call, _entry_metered(entry))
            if item not in executed:
                executed.append(item)
        return executed
    return None


async def _check_hub_saved_access(caller: Caller, db, rest: str, *, end_user: bool,
                                  replay: bytes = b"", replay_metered: bool = False) -> bool:
    """Recheck the hub version that produced a saved replay; False if `rest` is not a hub tool."""
    from .. import hub as hub_app

    target = rest
    doc: dict | None = None
    if replay:
        try:
            parsed = json.loads(replay)
        except (ValueError, UnicodeDecodeError):
            parsed = None
        if isinstance(parsed, dict):
            doc = parsed
            detail = doc.get("detail")
            recipe = doc.get("recipe") or (detail.get("recipe") if isinstance(detail, dict) else None)
            if isinstance(recipe, str) and "@" in recipe:
                saved_id, _ = hub_app.split_id(recipe)
                req_id, _ = hub_app.split_id(rest)
                if saved_id == req_id:
                    target = recipe
    hub_row = await hub_app.tool_for(
        db, target, live_only=False, caller_org_id=caller.org_id,
        caller_slug=caller.org.slug, caller_email=caller.email)
    if hub_row is None:
        return False
    uses = list((hub_row.manifest or {}).get("uses") or ())
    own_tools = {u for u in uses if "." not in u}
    executed = await _hub_executed_steps(db, hub_row, caller, doc) if doc is not None else None
    steps = [_HubStep(u, replay_metered) for u in uses] if executed is None else executed
    for step in steps:
        if step.call.split("/", 1)[0] in own_tools and hub_row.org_id != caller.org_id:
            continue
        await check_saved_access(
            caller, db, step.call, catalog_only=False, query=step.params, end_user=end_user,
            replay_metered=step.metered, served_on_platform=executed is not None and step.metered,
            hub_step=step)
    return True


async def check_saved_access(caller: Caller, db, rest: str, *, catalog_only: bool,
                             method: str = "GET", query: tuple = (), authorization_method: str = "",
                             end_user: bool = False, replay: bytes = b"", request_body: bytes = b"",
                             request_headers: dict[str, str] | None = None,
                             replay_metered: bool = False, served_on_platform: bool = False,
                             hub_step: _HubStep | None = None) -> None:
    """Recheck a saved answer or task against current permissions without executing a call."""
    denied = AuthorizationFailed("tool_access_denied", status_code=403,
                                 detail="You no longer have access to this tool. Ask a team admin for access.")
    try:
        own_checked = False
        if not catalog_only:
            try:
                target = await _resolve_call(rest, caller, db)
            except ResolutionFailed as exc:
                if exc.status_code != 404:
                    raise
            else:
                check_tool_use(caller, target.tool)
                if not replay_metered:
                    return
                own_checked = True
        ep = _catalog_endpoint_for(rest)
        if ep is None and not catalog_only:
            found = vendor_path_endpoint(rest, method, QueryValues(query))
            if found:
                ep, path_params = found
                query = query + path_params
        if ep is None:
            if (not catalog_only and hub_step is None
                    and await _check_hub_saved_access(
                        caller, db, rest, end_user=end_user, replay=replay, replay_metered=replay_metered)):
                return
            if own_checked:
                return
            raise denied
        route = None
        platform_served: set[str] = set()
        endpoints = [ep]
        routed_queries: dict[str, QueryValues] = {}
        if ep.get("kind") == "routed":
            if catalog_exclusion(caller, ep):
                raise denied
            route = ep["id"]
            envelope = json.loads(replay) if replay else {}
            detail = envelope.get("detail")
            meta = envelope.get("_treg") or (detail if isinstance(detail, dict) else {})
            routed_tier = meta.get("tier")
            if routed_tier == "credential":
                raise denied
            if routed_tier in ("platform", "anonymous") and isinstance(meta.get("served_by"), str) and meta["served_by"]:
                platform_served.add(meta["served_by"])
            for item in meta.get("tried") or ():
                if isinstance(item, dict) and int(item.get("charged_micro") or 0) > 0 and isinstance(item.get("endpoint_id"), str):
                    platform_served.add(item["endpoint_id"])
            for aux in (meta.get("verification"), meta.get("upgrade")):
                if isinstance(aux, dict) and int(aux.get("cost_micro") or 0) > 0 and isinstance(aux.get("served_by"), str):
                    platform_served.add(aux["served_by"])
            served = _routed_contributors(meta)
            if not served:
                if catalog_denial(caller, ep, "platform"):
                    raise denied
                if (
                    hub_step is not None
                    and access_policy.restricted(caller)
                    and any(s.startswith(grants.EXCEPT_PREFIX) for s in caller.membership.tool_access)
                ):
                    children = hub_step.catalog_children
                    if children is None:
                        children = ep.get("routed_children") or ()
                    cat = catalog_store.load()
                    if any(not (child := cat.by_id.get(name)) or catalog_exclusion(caller, child) for name in children):
                        raise denied
                return
            cat = catalog_store.load()
            endpoints = [cat.by_id.get(name) for name in served]
            routed_queries = _routed_probe_queries(cat, ep, endpoints, request_body, query)
        for endpoint in endpoints:
            if not endpoint or not (provider := oauth_providers.get(endpoint["provider"])):
                raise denied
            if end_user and provider.auth_kind == "oauth":
                raise denied
            methods = connection_authorization.select_endpoint_methods(endpoint, authorization_method)
            probe_query = QueryValues(query) if route is None else routed_queries.get(endpoint["id"])
            tool, secret, _ = await catalog_own_target(
                endpoint, provider, methods, caller, db, None, query=probe_query)
            platform_billed_oauth = (
                getattr(provider, "platform_billed", False)
                and endpoint["provider"] in get_settings().oauth_billed_set
            )
            on_tregs_account = (
                route is None and (tool is not None or secret is not None)
                and (
                    (served_on_platform and not platform_billed_oauth)
                    or await _made_on_tregs_account(
                        endpoint, provider, probe_query or QueryValues(()), request_body, request_headers, caller, db)
                )
            )
            if tool is not None and not on_tregs_account:
                check_tool_use(caller, tool)
                needs_platform = (
                    endpoint["id"] in platform_served
                    or (route is None and replay_metered and not platform_billed_oauth)
                )
                if needs_platform and catalog_denial(caller, endpoint, "platform", route):
                    raise denied
            else:
                tier = "credential" if secret is not None and not on_tregs_account else "platform"
                if catalog_denial(caller, endpoint, tier, route):
                    raise denied
    except (ResolutionFailed, ValueError) as exc:
        raise denied from exc


async def take_end_user_slot(end_user) -> None:
    """Count this call against its end user's daily call limit, free calls included, or refuse it."""
    now = utcnow_naive()
    async with session_maker() as db:
        admitted = await end_user_rules.take_call_slot(
            db, end_user.id, end_user.calls_per_day, now.date())
        await db.commit()
    if not admitted:
        raise AuthorizationFailed(
            "end_user_call_cap_reached", status_code=429, retry_after_s=seconds_to_midnight(now), detail={
                "error": "end_user_call_cap_reached", "end_user": end_user.external_id,
                "calls_per_day": end_user.calls_per_day,
                "message": (f"end user {end_user.external_id!r} has used their {end_user.calls_per_day} "
                            "calls for today")})


async def return_daily_slot(caller: Caller, slot_day: date | None) -> None:
    """Undo `authorize_call`'s call-count slot (taken on `slot_day`) for a call refused by the
    member's spend limit, so a member stopped by dollars does not also burn their call count.
    Best-effort."""
    if slot_day is None:
        return
    try:
        async with session_maker() as db:
            await usage_policy.return_daily_slot(db, caller.membership.id, slot_day)
            await db.commit()
    except Exception as exc:  # noqa: BLE001 - the refusal stands either way
        log.warning("daily-cap slot return failed for membership %s: %s", caller.membership.id, exc)
