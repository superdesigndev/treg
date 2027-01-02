"""Tag validation and budget policy shared by call and governance surfaces."""

import re
from dataclasses import dataclass
from datetime import datetime, timezone

from sqlalchemy import func, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

from ...caller_metadata import TAG_DEFAULT, _MAX_BUDGET_DIMS, _META_KEY_RE
from ...config import get_settings
from ...models import Membership, Org, TagBudget
from ..identity.access import Caller


META_MAX_KEYS = 5
_META_MAX_VALUE = 128
# Tag VALUES become storage keys (the idempotency scope, a TagBudget row, a TagSpend row), so the
# charset is an allowlist rather than a length check.
_META_VALUE_RE = re.compile(r"^[A-Za-z0-9._:-]{1,%d}$" % _META_MAX_VALUE)
# The dimension that scopes idempotency and defaults reports, for a team that never declared one.
DEFAULT_PRIMARY_DIM = "customer"
_MAX_TAG_VALUES = 10_000    # distinct values per dimension per org, bounded at WRITE (see tag_budget)


class BudgetPolicyError(Exception):
    """A tag or budget refusal translated by the calling interface."""

    def __init__(self, status_code: int, detail: str | dict) -> None:
        super().__init__(str(detail))
        self.status_code = status_code
        self.detail = detail


@dataclass(frozen=True)
class TagBudgetResult:
    row: TagBudget | None
    created: bool


def validate_tag_pair(key: str, value: str, *, where: str = "tag") -> tuple[str, str]:
    """One `dim=val` pair, validated the SAME way wherever it enters treg. THE only rule.

    Both doors have to agree, because a tag value becomes a storage key — the idempotency scope, a
    `TagBudget` row, a `TagSpend` row. `pinned_tags` arrives as JSON on the agent-mint endpoint and
    never passes the header parser, so validating only there would leave the identical hole open one
    route over (it did, until this function existed). `_parse_call_meta` therefore delegates here
    rather than repeating the checks: two copies of a storage-key rule is two chances to drift.

    `where` only names the source in the message ("X-Treg-Meta value" vs "tag value"); the rules
    themselves are identical by construction, which is the entire point.
    """
    key = (key or "").strip().lower()
    value = (value or "").strip()
    if not _META_KEY_RE.match(key):
        raise BudgetPolicyError(
            422, f"{key!r} is not a valid tag key — 1-32 chars of [a-z0-9_]")
    if not value or len(value) > _META_MAX_VALUE:
        raise BudgetPolicyError(
            422, f"{where} value for {key!r} must be 1-{_META_MAX_VALUE} characters")
    if "@" in value:
        # The ledger is append-only, so a tag written today cannot be erased later. An email here
        # is a permanent record of a person, which is not a thing we can undo on request.
        raise BudgetPolicyError(422, (
            f"{where} value for {key!r} looks like an email — use an opaque id: these tags are "
            f"written to an append-only ledger and cannot be deleted afterwards"))
    if not _META_VALUE_RE.match(value):
        raise BudgetPolicyError(422, (
            f"{where} value for {key!r} may only contain letters, digits and . _ - : "
            f"(these ids are used as storage keys)"))
    return key, value


def primary_dim_of(caller: Caller | None) -> str:
    """The tag key that scopes idempotency for this team. Per-org so a builder whose billing unit is a
    workspace is not forced to call it "customer"."""
    if caller is None:
        return DEFAULT_PRIMARY_DIM
    return (getattr(caller.org, "primary_dim", "") or DEFAULT_PRIMARY_DIM)


def budget_dims_of(org: Org) -> list[str]:
    """The keys this team may set budgets on — declared, because each one costs an indexed lookup on
    every call and a row per value. Bounded at `_MAX_BUDGET_DIMS`."""
    declared = getattr(org, "budget_dims", None)
    if not declared:
        return [getattr(org, "primary_dim", "") or DEFAULT_PRIMARY_DIM]
    return [str(d) for d in declared][:_MAX_BUDGET_DIMS]


def effective_daily_cap(org: Org) -> int:
    """This team's limit on daily tier-4 spend: their own figure, else the deployment default.
    0 = no limit.

    The figure is the team's protection against a runaway agent draining a balance that auto-top-up
    keeps refilling, so it is theirs to set in either direction. An `Org.daily_cap_micro` of 0 means
    "never set one", which follows the deployment default (itself 0 = none, by default) rather than
    freezing the team at whatever that default happened to be the day they signed up.
    """
    own = int(getattr(org, "daily_cap_micro", 0) or 0)
    return own if own > 0 else get_settings().platform_daily_cap_micro


MEMBER_SPEND_EXEMPT_ROLES = frozenset({"owner", "admin"})


def member_daily_spend_cap(membership, org: Org) -> int | None:
    """The daily spend limit on treg's keys that applies to one member, in micro-USD, or None.

    The member's own figure wins (-1 = no limit). Without one, the team default applies to every
    member and agent, but never to an owner or admin: the people who set limits are not held by them.
    """
    own = membership.daily_spend_cap_micro
    if own is not None:
        return None if own < 0 else int(own)
    if membership.role in MEMBER_SPEND_EXEMPT_ROLES:
        return None
    team = org.member_daily_spend_cap_micro
    return None if team is None or team < 0 else int(team)


async def reset_member_spend_caps(db: AsyncSession, org_id: int) -> int:
    """Put every member and agent of the team back on the team default; returns how many changed.

    Setting the team default means "this, for all": each member's or agent's own figure (an amount
    or -1) is cleared. Owners and admins keep theirs, because the team default never applies to
    them. Does not commit.
    """
    result = await db.execute(
        update(Membership)
        .where(Membership.org_id == org_id,
               Membership.role.not_in(MEMBER_SPEND_EXEMPT_ROLES),  # type: ignore[union-attr]
               Membership.daily_spend_cap_micro.is_not(None))  # type: ignore[union-attr]
        .values(daily_spend_cap_micro=None))
    return int(result.rowcount or 0)


async def tag_budget(db: AsyncSession, org_id: int, dim: str, val: str,
                      create: bool = False) -> TagBudgetResult:
    """This team's budget row for one tag value, creating it on first sighting when asked.

    Auto-created, so a builder never pre-registers a user before their first call can carry an id.
    The row also BOUNDS cardinality: the count runs only on the miss path, so steady state stays one
    indexed lookup. Bounding has to happen at the write — a limit checked when a report is run is
    checked after the rows already exist.
    """
    row = (await db.execute(select(TagBudget).where(
        TagBudget.org_id == org_id, TagBudget.dim == dim, TagBudget.val == val))).scalar_one_or_none()
    if row is not None or not create:
        return TagBudgetResult(row=row, created=False)
    seen = (await db.execute(select(func.count()).select_from(TagBudget).where(
        TagBudget.org_id == org_id, TagBudget.dim == dim))).scalar() or 0
    if seen >= _MAX_TAG_VALUES:
        raise BudgetPolicyError(429, {
            "error": "tag_cardinality_exceeded", "dim": dim,
            "message": (f"this team has already used {seen} distinct {dim!r} values, the limit. A tag "
                        f"that changes every call (a session or request id) is not a budget "
                        f"dimension — tag by the unit you bill."),
        })
    row = TagBudget(org_id=org_id, dim=dim, val=val, auto=True)
    # Concurrent first sightings race on uq_tagbudget_org_dim_val; the loser reads the winner's row.
    # The flush keeps the caller's other pending changes out of the savepoint a conflict rolls back.
    await db.flush()
    try:
        async with db.begin_nested():
            db.add(row)
    except IntegrityError:
        row = (await db.execute(select(TagBudget).where(
            TagBudget.org_id == org_id, TagBudget.dim == dim,
            TagBudget.val == val))).scalar_one()
        return TagBudgetResult(row=row, created=False)
    return TagBudgetResult(row=row, created=True)


async def lock_org(db: AsyncSession, org_id: int) -> Org:
    """Lock and refresh the org row so concurrent tag-dimension and budget writes serialize."""
    return (await db.execute(
        select(Org).where(Org.id == org_id).with_for_update().execution_options(populate_existing=True)
    )).scalar_one()


async def apply_tag_settings(
    db: AsyncSession,
    org: Org,
    *,
    budget_dims: list[str] | None,
    dims_sent: bool,
    primary_dim: str | None,
    primary_sent: bool,
) -> None:
    """Validate and apply tag-dimension settings on a locked org row without committing."""
    apply_dims = dims_sent and budget_dims is not None
    apply_primary = primary_sent and bool(primary_dim)
    if not (apply_dims or apply_primary):
        return
    next_dims = org.budget_dims
    next_primary = org.primary_dim
    if apply_dims:
        dims = list(dict.fromkeys(d.strip().lower() for d in budget_dims if d and d.strip()))
        if len(dims) > _MAX_BUDGET_DIMS:
            raise BudgetPolicyError(422, (
                f"at most {_MAX_BUDGET_DIMS} budget dimensions — each one is an indexed lookup on "
                f"every call and a row per distinct value"))
        for d in dims:
            if not _META_KEY_RE.match(d):
                raise BudgetPolicyError(422, f"{d!r} is not a valid tag key")
        next_dims = dims or None
    if apply_primary:
        assert primary_dim is not None
        if not _META_KEY_RE.match(primary_dim):
            raise BudgetPolicyError(422, f"{primary_dim!r} is not a valid tag key")
        next_primary = primary_dim
    effective_next = set(next_dims) if next_dims else {next_primary or DEFAULT_PRIMARY_DIM}
    removed = [d for d in budget_dims_of(org) if d not in effective_next]
    if removed:
        in_use = (await db.execute(
            select(TagBudget.dim)
            .where(TagBudget.org_id == org.id, TagBudget.auto.is_(False), TagBudget.dim.in_(removed))
            .distinct()
        )).scalars().all()
        if in_use:
            raise BudgetPolicyError(422, (
                f"clear limits on {', '.join(sorted(in_use))} before removing the tag"))
    if apply_dims:
        org.budget_dims = next_dims
    if apply_primary:
        org.primary_dim = next_primary


_MUTABLE_BUDGET_FIELDS = ("daily_cap_micro", "monthly_cap_micro", "calls_per_day", "status", "note")


async def upsert_tag_budget(
    db: AsyncSession, org: Org, dim: str, val: str, *, fields: dict,
) -> TagBudget:
    """Validate, auto-declare the dimension if needed, and upsert one tag budget without committing."""
    if not _META_KEY_RE.match(dim):
        raise BudgetPolicyError(422, f"{dim!r} is not a valid tag key")
    if val != TAG_DEFAULT:
        validate_tag_pair(dim, val)
    updates = {k: v for k, v in fields.items() if k in _MUTABLE_BUDGET_FIELDS}
    if not updates:
        raise BudgetPolicyError(422, "send at least one limit, status or note")
    status = updates.get("status")
    if status is not None and status not in ("active", "blocked"):
        raise BudgetPolicyError(422, "status must be 'active' or 'blocked'")
    for cap_field in ("daily_cap_micro", "monthly_cap_micro"):
        value = updates.get(cap_field)
        if value is not None and value < 0:
            raise BudgetPolicyError(422, f"{cap_field} must be >= 0")
    calls_per_day = updates.get("calls_per_day")
    if calls_per_day is not None and calls_per_day < -1:
        raise BudgetPolicyError(422, "calls_per_day must be -1 (unlimited) or >= 0")
    declared = budget_dims_of(org)
    if dim not in declared:
        if len(declared) >= _MAX_BUDGET_DIMS:
            raise BudgetPolicyError(422, {
                "error": "too_many_budget_dimensions", "dim": dim, "declared": declared,
                "limit": _MAX_BUDGET_DIMS,
                "message": (f"budgets are already set up on {', '.join(declared)} — {_MAX_BUDGET_DIMS} "
                            f"is the limit, because each one is checked on every call. Remove one "
                            f"first if you want to budget on {dim!r} instead."),
            })
        org.budget_dims = [*declared, dim]
    result = await tag_budget(db, org.id, dim, val, create=True)
    row = result.row
    assert row is not None
    row.auto = False
    for field, value in updates.items():
        setattr(row, field, value)
    row.updated_at = datetime.now(timezone.utc).replace(tzinfo=None)
    return row


async def delete_tag_budget(db: AsyncSession, org_id: int, dim: str, val: str) -> bool:
    """Delete one tag budget row if it exists without committing."""
    result = await tag_budget(db, org_id, dim, val)
    if result.row is None:
        return False
    await db.delete(result.row)
    return True
