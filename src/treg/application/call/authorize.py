"""Framework-neutral authorization for a resolved proxied call."""

import logging
from collections.abc import Iterable
from datetime import date
from urllib.parse import urlsplit

from ... import oauth_providers
from ...infra.db import autocommit_connection, session_maker
from ...domain.connections import end_users as end_user_rules
from ...domain.governance import access as access_policy
from ...domain.governance import usage as usage_policy
from ...domain.identity.access import Caller
from ...models import Tool
from ...timeutil import seconds_to_midnight, utcnow_naive
from .types import AuthorizationFailed

log = logging.getLogger("treg.call")


async def authorize_call(
    *, caller: Caller, tool: Tool, upstream_url: str, method: str,
    headers: tuple[tuple[bytes, bytes], ...] = (), query: tuple[tuple[str, str], ...] = (),
) -> date | None:
    """Run the no-money gates in their frozen path, ACL, deny, member-cap order. Returns the UTC
    day the member's call slot was taken on, or None when no slot was taken. `headers` and `query`
    are the request's own: a method override in them is matched by deny rules too."""
    _check_path(upstream_url)
    async with session_maker() as db:
        _check_tool_use(caller, tool)
        # Policy deny is evaluated on the RESOLVED upstream, so it sees the real host/path/method
        # whichever shape the caller used. The relay never follows redirects, so a blocked host
        # cannot be reached through a 3xx bounce.
        overrides = access_policy.method_overrides(headers, query)
        try:
            for url in [upstream_url, *oauth_providers.legacy_aliases(upstream_url)]:
                await access_policy.enforce_deny(caller, url, method, db, tool.project_id,
                                                 overrides=overrides)
        except access_policy.AccessPolicyError as exc:
            raise AuthorizationFailed(
                "policy_denied", status_code=403, detail=exc.detail) from exc
    slot_day = None
    if caller.membership.daily_call_cap >= 0:  # per-user daily cap; unmetered members skip it
        try:
            async with autocommit_connection() as connection:
                slot_day = await usage_policy.enforce_daily_cap(caller, connection)
        except usage_policy.UsagePolicyError as exc:
            raise AuthorizationFailed(
                "daily_cap_reached", status_code=429, detail=exc.detail) from exc
        except Exception as exc:  # noqa: BLE001 - a courtesy limit fails open (enforce_daily_cap)
            log.warning("daily-cap check failed for membership %s: %s", caller.membership.id, exc)
    return slot_day


def authorize_sponsored_call(
    *, caller: Caller, tool: Tool, upstream_url: str, method: str,
    deny_rules: Iterable[access_policy.DenyRuleView],
    headers: tuple[tuple[bytes, bytes], ...] = (), query: tuple[tuple[str, str], ...] = (),
) -> None:
    """`authorize_call`'s path, ACL and deny gates for a sponsored call, on the caller's deny rules
    already read (`SponsoredCall`), so no session. The member call cap is not taken: a sponsored
    call is not recorded, and the policy extension limits these calls instead."""
    _check_path(upstream_url)
    _check_tool_use(caller, tool)
    overrides = access_policy.method_overrides(headers, query)
    try:
        for url in [upstream_url, *oauth_providers.legacy_aliases(upstream_url)]:
            access_policy.check_deny(deny_rules, url, method, tool.project_id, overrides=overrides)
    except access_policy.AccessPolicyError as exc:
        raise AuthorizationFailed("policy_denied", status_code=403, detail=exc.detail) from exc


def _check_path(upstream_url: str) -> None:
    if access_policy.has_dot_segment(urlsplit(upstream_url).path):
        raise AuthorizationFailed(
            "invalid_target", status_code=400,
            detail="the upstream path has a dot segment (`.` or `..`, in any encoding), which treg "
                   "does not relay: the upstream would resolve it to another path than the one asked for")


def _check_tool_use(caller: Caller, tool: Tool) -> None:
    """Per-member tool + project ACL (NULL access = all; admins exempt)."""
    try:
        access_policy._require_tool_use(caller, tool)
    except access_policy.AccessPolicyError as exc:
        raise AuthorizationFailed("tool_access_denied", status_code=403, detail=exc.detail) from exc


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
