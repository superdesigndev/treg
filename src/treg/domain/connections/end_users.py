"""Rules for a team's end users: their ids, and where a connect may send them back to."""

from __future__ import annotations

import re
from datetime import date
from urllib.parse import urlencode, urlsplit, urlunsplit

from sqlalchemy import case, update
from sqlalchemy.ext.asyncio import AsyncSession

from ...infra.day_counter import newer_day
from ...models import EndUser

MAX_RETURN_HOSTS = 20

ASK = "ask treg (dev@treg.to) to turn it on"
DISABLED = f"Managed Auth (connecting your end users' accounts) is not turned on for this team; {ASK}"


def provider_off(service: str, allowed: list[str] | None, paused: frozenset[str],
                 team_off: list[str] | None = None) -> str:
    """Why a team's end users may not use this provider, or "". `paused` is off for every team and
    wins over the list treg allows the team (`allowed`); a provider that list does not name is off.
    `team_off` is what the team itself turned off."""
    if service in paused:
        return f"{service} is turned off for Managed Auth on treg"
    if service not in (allowed or []):
        on = ", ".join(p for p in allowed or [] if p not in paused) or "none"
        return f"{service} is not turned on for this team's end users (on: {on}); {ASK}"
    if service in (team_off or []):
        return f"{service} is turned off for this team's end users; a team admin can turn it on in Team > Managed Auth"
    return ""


def effective_limit(own: int | None, team: int | None) -> int | None:
    """One end user's limit: their own figure, else the team's. None = no limit."""
    limit = team if own is None else own
    return None if limit is None or limit < 0 else limit


async def take_call_slot(db: AsyncSession, end_user_id: int, cap: int, today: date) -> bool:
    """Count one call against the end user's daily limit, or say no. One conditional UPDATE, so
    calls at the same moment cannot pass the limit together. A call that waited for the row past
    midnight and finds the new day's count leaves it as it is. Does not commit."""
    used = case((EndUser.calls_today_day == today, EndUser.calls_today), else_=0)
    newer = newer_day(EndUser.calls_today_day, today)
    result = await db.execute(
        update(EndUser).where(EndUser.id == end_user_id, used < cap)
        .values(
            calls_today=case((newer, EndUser.calls_today), else_=used + 1),
            calls_today_day=case((newer, EndUser.calls_today_day), else_=today)))
    return result.rowcount == 1


def reads_team_account(ep: dict, auth_kind: str) -> bool:
    """Whether this catalog tool would act on the team's own account in an end user's call: its data,
    its settings, or a private resource the team made there. An OAuth provider never does: its call
    runs on the end user's connection. A tool that reads one job by its id is checked by its owner
    instead (`resource_ownership.requires`)."""
    required = (ep.get("resource_ownership") or {}).get("requires") or {}
    if auth_kind == "oauth" or required and not required.get("optional"):
        return False
    managed = (ep.get("managed_resource") or {}).get("operation")
    return bool(ep.get("scope") == "own_account" or ep.get("kind") == "account"
                or ep.get("team_label") or managed not in (None, "use"))


_EXTERNAL_ID = re.compile(r"[A-Za-z0-9._:@+=-]{1,128}")
_HOST = re.compile(r"(?=.{1,253}$)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)(\.[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)+")


class EndUserRuleError(ValueError):
    pass


def valid_external_id(value: str) -> str:
    if not _EXTERNAL_ID.fullmatch(value or ""):
        raise EndUserRuleError(
            "end user id must be 1-128 characters of letters, digits and . _ : @ + = -")
    return value


MAX_LABEL = 120


def valid_label(value: str | None) -> str | None:
    """A readable name for an end user: trimmed, printable, at most MAX_LABEL characters."""
    if value is None:
        return None
    label = " ".join(value.split())
    if len(label) > MAX_LABEL or any(not c.isprintable() for c in label):
        raise EndUserRuleError(f"label must be printable text of at most {MAX_LABEL} characters")
    return label or None


def valid_return_hosts(hosts: list[str]) -> list[str]:
    out: list[str] = []
    for raw in hosts:
        host = (raw or "").strip().lower().rstrip(".")
        if not _HOST.fullmatch(host):
            raise EndUserRuleError(f"{raw!r} is not a host name (example: app.example.com)")
        if host not in out:
            out.append(host)
    if len(out) > MAX_RETURN_HOSTS:
        raise EndUserRuleError(f"at most {MAX_RETURN_HOSTS} return hosts")
    return out


def valid_return_url(url: str, allowed_hosts: list[str] | None) -> str:
    """An https URL on one of the team's listed hosts, with no user info and no fragment."""
    if not url:
        return ""
    parts = urlsplit(url)
    host = (parts.hostname or "").rstrip(".")
    if (parts.scheme != "https" or not host or parts.username is not None
            or parts.password is not None or parts.fragment or "\\" in url
            or any(ord(c) < 0x21 for c in url)):
        raise EndUserRuleError("return_url must be a plain https URL")
    if host not in (allowed_hosts or []):
        raise EndUserRuleError(
            f"return_url host {host!r} is not in the team's connect return hosts")
    return url


def return_redirect(return_url: str, **params: str) -> str:
    """`return_url` with the connect result appended to its query."""
    parts = urlsplit(return_url)
    extra = urlencode({k: v for k, v in params.items() if v})
    query = f"{parts.query}&{extra}" if parts.query else extra
    return urlunsplit((parts.scheme, parts.netloc, parts.path, query, ""))
