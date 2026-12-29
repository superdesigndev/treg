"""Tool, project, and upstream deny policy shared by call, run, and resource surfaces."""

from collections.abc import Callable, Iterable
from dataclasses import dataclass
import re
from urllib.parse import unquote, urlsplit

from sqlalchemy import or_
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

from ...models import DenyRule, Tool
from ..identity.access import Caller


def pinned_tag_predicates(column, pinned_tags: dict | None) -> list:
    """Match every server-enforced pin in SQL, before pagination or loading result bodies.

    Missing/NULL tags fail closed. An unpinned reader retains the enclosing org scope.
    JSON string extraction is portable across the supported SQLite and PostgreSQL engines.
    """
    return [column[key].as_string() == value for key, value in (pinned_tags or {}).items()]


class AccessPolicyError(Exception):
    """A tool or project ACL refusal translated by the calling interface."""

    def __init__(self, detail: str) -> None:
        super().__init__(detail)
        self.detail = detail


_catalog_id: Callable[[str], bool] | None = None


def configure_catalog_ids(is_catalog_id: Callable[[str], bool]) -> None:
    global _catalog_id
    _catalog_id = is_catalog_id


def restricted(caller: Caller) -> bool:
    return caller.role != "owner" and caller.membership.tool_access is not None


def credential_denial(endpoint_id: str) -> str:
    return (f"you don't have access to the tool {endpoint_id!r} on a saved credential or an end user's "
            "connection. Ask an admin to register a team tool and grant its name, or use an unrestricted "
            "caller for an end user's connection.")


def is_team_entry(name: str) -> bool:
    """Catalog IDs and wildcards cannot grant a same-named team tool or skill."""
    return not name.startswith("catalog:") and ("." not in name or (_catalog_id is not None and not _catalog_id(name)))


def team_name_allowed(caller: Caller, name: str) -> bool:
    return not restricted(caller) or (name in caller.membership.tool_access and is_team_entry(name))


def require_tool_access(caller: Caller, tool_name: str) -> None:
    """Gate any use of a tool (proxy call + both run tiers) on the member's tool ACL."""
    if not team_name_allowed(caller, tool_name):
        raise AccessPolicyError(
            f"you don't have access to the tool {tool_name!r} in this team — an admin can grant it "
            "(dashboard → Team, or `treg org access <you> --tools …`)")


def require_end_user(caller: Caller) -> None:
    """Whether the caller may act for the team's end users.

    A pinned key may be handed to one customer's machine, so it cannot act for any end user."""
    if caller.membership.pinned_tags:
        raise AccessPolicyError("a key with pinned tags cannot act for end users; use a team key on your server")


def _project_allowed(caller: Caller, tool: Tool) -> bool:
    """Per-member PROJECT scope, the coarse dial above the per-tool one.

    NULL `project_access` = the whole org (the default, so nothing changed when projects landed), and a
    tool with NULL `project_id` is ORG-WIDE and always in scope — which is every tool that existed
    before projects. Owner is never restricted, matching `team_name_allowed`. Pure: `project_access` holds
    project IDs, so this is a set test with no query, even on the proxy's hot path."""
    if caller.role == "owner":
        return True
    access = caller.membership.project_access
    return access is None or tool.project_id is None or tool.project_id in access


def usable_tools(caller: Caller, tools) -> list[Tool]:
    """The team's tools this caller may use: what `/tools` lists and bare `treg` names."""
    return [t for t in tools if tool_usable(caller, t)]


async def usable_tools_of(db: AsyncSession, caller: Caller) -> list[Tool]:
    """The caller's team's tools it may use, read: what `/tools` and MCP's `my_tools` list."""
    rows = (await db.execute(select(Tool).where(Tool.org_id == caller.org_id))).scalars().all()
    return usable_tools(caller, rows)


def tool_usable(caller: Caller, tool: Tool) -> bool:
    """The two ACL axes compose as AND: the project scope AND the per-tool list must both allow it.
    `project_access=[X]` with `tool_access=NULL` therefore means "every tool in project X, including
    ones added later" — the composition that makes the coarse dial useful on its own."""
    return team_name_allowed(caller, tool.name) and _project_allowed(caller, tool)


def require_tool_use(caller: Caller, tool: Tool) -> None:
    """Gate any use of a tool (proxy call + both run tiers) on BOTH ACL axes."""
    require_tool_access(caller, tool.name)
    if not _project_allowed(caller, tool):
        raise AccessPolicyError(
            f"the tool {tool.name!r} belongs to a project you're not scoped to — an admin can grant it "
            "(dashboard → Team, or `treg org access <you> --projects …`)")


# Request parts an upstream may read as the method to run instead of the one the request was sent
# with: Meta's Graph API runs `GET ?method=post` (or `delete`) as that method; Laravel, Symfony,
# Spring and Express apps take a query `_method` (Rails reads `_method` only from a POST form
# body); `X-HTTP-Method-Override` is the header Google's APIs and most web frameworks honour,
# `X-Method-Override` a common variant, and `X-HTTP-Method` the OData one. Rack and CGI servers
# fold `_` and `-` in a header name into one key, so either spelling counts.
_OVERRIDE_PARAMS = frozenset({"method", "_method"})
_OVERRIDE_HEADERS = frozenset({b"x-http-method-override", b"x-method-override", b"x-http-method"})


def method_overrides(
    headers: Iterable[tuple[bytes, bytes]], query: Iterable[tuple[str, str]],
) -> tuple[str, ...]:
    """Every method a request asks its upstream to run in place of the one it was sent with,
    uppercased: each override header and query parameter, names and values case-insensitive (a
    header name with `_` for `-` included), a comma list read as several. Nothing here changes
    what is relayed."""
    values = [value.decode("latin-1") for name, value in headers
              if name.lower().replace(b"_", b"-") in _OVERRIDE_HEADERS]
    values += [value for name, value in query if name.lower() in _OVERRIDE_PARAMS]
    return tuple(dict.fromkeys(
        part.strip().upper() for value in values for part in value.split(",") if part.strip()))


def canonical_path(path: str) -> str:
    """The path as an upstream may route it: every percent-escape decoded (twice-encoded ones
    included), `\\` read as `/`, and a run of slashes read as one. Policy matches this spelling
    so another spelling of the same route cannot dodge it; the request itself is relayed as sent."""
    for _ in range(3):
        decoded = unquote(path)
        if decoded == path:
            break
        path = decoded
    return re.sub(r"/{2,}", "/", path.replace("\\", "/")) or "/"


def has_dot_segment(path: str) -> bool:
    """Whether any spelling of `path` holds a `.` or `..` segment, which an upstream resolves to
    another path than the one policy was checked against."""
    return any(segment in (".", "..") for segment in canonical_path(path).split("/"))


@dataclass(frozen=True)
class DenyRuleView:
    """A `DenyRule` as the call path reads it, kept apart from its session."""
    user_id: int | None
    project_id: int | None
    host: str
    path_prefix: str
    method: str
    note: str


def deny_match(rules: Iterable[DenyRule | DenyRuleView], host: str, path: str, method: str,
                overrides: Iterable[str] = ()) -> DenyRule | DenyRuleView | None:
    """The FIRST rule that matches — pure, so it unit-tests without a DB (like `localrun.check_deny`).

    An empty field on a rule means "any", so `{method: "DELETE"}` blocks every delete and
    `{host: "api.stripe.com"}` blocks that upstream entirely. Host is compared case-insensitively;
    the path match is a prefix, anchored at `/` so `/v1/charges` cannot be dodged by `/v1/chargesX`.
    A method rule matches the method the request was sent with and each of its `overrides`
    (`method_overrides`), so an override can add a refusal and never remove one.
    """
    host = host.lower()
    methods = {m.upper() for m in (method, *overrides)}
    path = canonical_path(path or "/")
    for r in rules:
        if r.host and r.host.lower() != host:
            continue
        if r.method and r.method.upper() not in methods:
            continue
        if r.path_prefix:
            p = canonical_path("/" + r.path_prefix).rstrip("/")
            # Anchored at a segment boundary: `/v1/charges` must NOT match `/v1/chargesX`.
            if not (path == p or path.startswith(p + "/")):
                continue
        return r
    return None


async def org_deny_rules(caller: Caller, db: AsyncSession) -> list[DenyRule]:
    """This caller's applicable rules: the org-wide ones plus the ones aimed at them specifically."""
    return list((await db.execute(select(DenyRule).where(
        DenyRule.org_id == caller.org_id,
        or_(DenyRule.user_id.is_(None), DenyRule.user_id == caller.membership.user_id),
    ))).scalars().all())


async def caller_deny_rules(caller: Caller, db: AsyncSession) -> tuple[DenyRuleView, ...]:
    """`org_deny_rules`, detached from the session, for a caller's facts kept between calls."""
    return tuple(DenyRuleView(user_id=r.user_id, project_id=r.project_id, host=r.host,
                              path_prefix=r.path_prefix, method=r.method, note=r.note)
                 for r in await org_deny_rules(caller, db))


async def enforce_deny(
    caller: Caller, url: str, method: str, db: AsyncSession, tool_project_id: int | None = None,
    *, overrides: tuple[str, ...] = (),
) -> None:
    """Block a call the org's policy forbids. Deliberately applies to EVERY role including owner: a
    deny rule is a guardrail, not a permission tier — an owner who disagrees deletes the rule rather
    than quietly bypassing it. The refusal names the rule, mirroring `localrun.check_deny`'s
    "a refusal can name its source".

    `tool_project_id` = the project of the tool this call goes through (every enforcement point has
    resolved a Tool by then). A project-scoped rule (`project_id` set) fires only on that project's
    tools; an org-wide-tool call (`tool_project_id` None) is never caught by one."""
    check_deny(await org_deny_rules(caller, db), url, method, tool_project_id, overrides=overrides)


def check_deny(rules: Iterable[DenyRule | DenyRuleView], url: str, method: str,
               tool_project_id: int | None = None, *, overrides: tuple[str, ...] = ()) -> None:
    """`enforce_deny` over rules already read."""
    rules = [r for r in rules if r.project_id is None or r.project_id == tool_project_id]
    if not rules:
        return
    try:
        parts = urlsplit(url)
    except ValueError:
        return
    rule = deny_match(rules, parts.netloc, parts.path, method, overrides)
    if rule is None:
        return
    why = f" ({rule.note})" if rule.note else ""
    scope = "this team" if rule.user_id is None else "you"
    in_proj = " in this project" if rule.project_id is not None else ""
    asked = (f" (this {method.upper()} asks the upstream to run it as {rule.method.upper()})"
             if rule.method and rule.method.upper() != method.upper() else "")
    raise AccessPolicyError(
        f"blocked by a policy rule on {scope}{in_proj}{why} — "
        f"{rule.method or 'any'} {rule.host or 'any host'}{rule.path_prefix or ''}{asked}")
