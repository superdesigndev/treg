"""Reservation and spend-cap helpers for metered calls."""

import asyncio
import contextvars
import functools
import json
import logging
import math
import random
import re
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone

from sqlalchemy import event, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

from ...application import billing
from ...caller_metadata import TAG_DEFAULT
from ...email import autotopup_declined_text
from ...config import get_settings
from ...domain import money as ledger
from ...domain.money import allowance as money_allowance
from ...domain.catalog import store as catalog_store
from ...domain.governance import budgets as budget_policy
from ...domain.governance.usage import day_start_utc
from ...domain.identity.access import Caller, role_at_least
from ...infra.db import is_db_busy, read_session, session_maker
from ...infra import empty_balance, money_admission, team_backpressure
from ...infra.money_session import money_session
from ...infra.money_timing import observe_money
from ...infra.money_trace import mark_money, money_stage
from ...infra.structured_logging import get_logger
from ...models import Org, TagBudget
from ...timeutil import seconds_to_midnight, utcnow_naive
from . import allowance as allowance_runtime
from . import idempotency
from .intake import CallMeta, END_USER_TAG, TagLimits, _NO_META
from .resolve import MarketplaceCall
from .types import ReservationFailed


# A keyless wallet's request (docs/context/architecture/agent-payments.md): its reservations
# take no allowance, so the wallet's credit is its team's balance alone, which the payment path
# reads to decide whether a payment draws credit or settles.
keyless_payer: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "treg_keyless_payer", default=False)


_limit_check_log = logging.getLogger("treg.limit_check")


def _limit_check_unavailable(check: str, kind: str, org_id: int, exc: BaseException,
                             detail: dict | str, subject: str = "") -> ReservationFailed:
    """A spend limit that could not be read: refused, as a 503 of treg's own, never as the cap.

    The checks run on the session the hold is then written on, so a database that cannot answer
    one cannot take the hold either. Nothing was reserved and nothing was sent; the caller retries
    after `Retry-After`. One `limit_check_unavailable` line per call whose limit could not be read
    counts them; a $0 call admitted anyway also logs `limit_check_unavailable_admitted`."""
    retry_base_s = get_settings().money_admission_retry_after_s
    retry_after_s = random.randint(retry_base_s, 2 * retry_base_s)
    cause = ("db_busy" if is_db_busy(exc)
             else "statement_timeout" if getattr(getattr(exc, "orig", None), "sqlstate", None) == "57014"
             else "error")
    try:
        _limit_check_log.warning(
            "limit_check_unavailable check=%s org_id=%s%s cause=%s error=%s: %s",
            check, org_id, f" {subject}" if subject else "", cause, type(exc).__name__, exc)
    except Exception:  # noqa: BLE001 - diagnostics cannot change the refusal
        pass
    return ReservationFailed(kind, status_code=503, detail=detail, retry_after_s=retry_after_s)


# Refusals that say a limit could not be read, not that it was reached.
LIMIT_CHECK_UNAVAILABLE = frozenset({"trial_allowance_unavailable", "platform_cap_unavailable",
                                     "member_spend_cap_unavailable", "tag_budget_unavailable"})


@asynccontextmanager
async def reserve_admission(org_id: int) -> AsyncIterator[None]:
    """Reject a contended reserve before its money session, after releasing partial gates."""
    try:
        async with money_admission.admit(
            money_admission.require_balance_orgs([org_id]), operation="reserve",
        ):
            yield
    except money_admission.ReserveAdmissionTimeout as exc:
        team_backpressure.note_admission_timeout(org_id)
        # Money admission owns its retry floor, with integer-second jitter for Retry-After.
        retry_base_s = get_settings().money_admission_retry_after_s
        retry_after_s = random.randint(retry_base_s, 2 * retry_base_s)
        try:
            logging.getLogger("treg.money_admission").warning(
                "money_admission_rejected operation=reserve org_id=%s reason=wait_timeout retry_after_s=%s",
                org_id, retry_after_s)
        except Exception:  # noqa: BLE001 - diagnostics cannot change the refusal
            pass
        raise ReservationFailed("money_admission_timeout", status_code=429, detail={
            "error": "money_admission_timeout",
            "message": "the team's money queue is busy; retry shortly. Nothing was reserved or charged.",
        }, retry_after_s=retry_after_s) from exc


async def backpressure_admit(org_id: int):
    """A place for one metered call while the team is throttled (money.md "Team backpressure"),
    or None. Refuses at once, before any money work, when every place is taken."""
    try:
        return await team_backpressure.admit(org_id)
    except team_backpressure.Throttled as exc:
        raise ReservationFailed("team_backpressure", status_code=429, detail={
            "error": "team_backpressure",
            "message": (f"this team's calls are arriving faster than treg can settle their "
                        f"charges, so it runs at most {exc.max_in_flight} paid calls at once "
                        f"until it catches up. Send fewer at once and retry after "
                        f"{exc.retry_after_s} s. Nothing was reserved or charged."),
            "max_in_flight": exc.max_in_flight,
            "retry_after_s": exc.retry_after_s,
        }, retry_after_s=exc.retry_after_s) from None


async def _committed_today(org_id: int) -> int:
    """The day's committed spend (`allowance.committed_today`), read on its own session."""
    async with read_session() as db:
        return await money_allowance.committed_today(db, org_id)


async def _enforce_platform_daily_cap(caller: Caller, add_micro: int, db: AsyncSession) -> None:
    """Per-org, per-UTC-day ceiling on tier-4 spend. FAIL-CLOSED, unlike `_enforce_daily_cap`: that one
    meters calls and may let a few extra through under load, this one meters OUR money, so a query that
    cannot answer refuses the call. The cap is the blast radius of a runaway agent (and of a pricing
    mistake in the catalog) — the balance alone is not enough, because auto-top-up can refill it."""
    cap = budget_policy.effective_daily_cap(caller.org)
    if cap <= 0:  # no limit applies: the balance (and the auto-top-up monthly cap) is the bound
        return
    try:
        # Today's counter plus what an allowance can still spend today outside it. Read from
        # the rows, not from the allowance switch: a hold and its queued charges outlive it.
        spent = await money_allowance.committed_today(db, caller.org_id)
    except Exception as exc:  # cannot verify the ceiling ⇒ do not spend
        raise _limit_check_unavailable("platform_daily_cap", "platform_cap_unavailable",
                                       caller.org_id, exc, detail=(
            "cannot verify today's platform spend right now — refusing to spend the team balance "
            "(retry shortly, or use your own key: treg connections connect)")) from exc
    if spent + add_micro > cap:
        raise ReservationFailed("platform_daily_cap_reached", status_code=429, detail={
            "error": "platform_daily_cap_reached",
            "message": (f"this team has reached its daily limit for calls on treg's keys "
                        f"(${ledger.usd(spent):g} of ${ledger.usd(cap):g} today). It resets at 00:00 UTC. "
                        f"To keep going now, connect your own key: "
                        f"treg connections connect --provider <provider>"),
            "spent_today_micro": spent, "daily_cap_micro": cap, "estimated_cost_micro": add_micro,
        })


async def _enforce_member_spend_cap(caller: Caller, add_micro: int, db: AsyncSession, *,
                                    reap: bool = True) -> int | None:
    """Refuse a call that would take this member past their daily spend limit on treg's keys.
    Returns the member id to attribute the hold to when a limit applies, else None.
    `reap=False` keeps the check read-only, for a caller outside money admission.

    FAIL-CLOSED, like the platform cap: it limits money. SOFT like the tag caps: the figure is an
    aggregate over `MemberSpend`, so concurrent calls can each pass and together overshoot by at most
    their estimates. The org balance and the platform daily cap are the hard gates behind it.
    """
    cap = budget_policy.member_daily_spend_cap(caller.membership, caller.org)
    if cap is None:
        return None
    try:
        spent = await ledger.member_spent_since(db, caller.membership.id, day_start_utc())
        # A crashed call's expired hold still counts here. `reserve_in_transaction` reaps those, but
        # only after this gate, so a refusal reaps first and reads again.
        if reap and spent + add_micro > cap and await ledger.reap_stale_holds(db, org_id=caller.org_id):
            spent = await ledger.member_spent_since(db, caller.membership.id, day_start_utc())
    except Exception as exc:  # cannot verify the limit => do not spend
        raise _limit_check_unavailable("member_spend_cap", "member_spend_cap_unavailable",
                                       caller.org_id, exc,
                                       subject=f"membership_id={caller.membership.id}", detail={
            "error": "member_spend_cap_unavailable",
            "message": "cannot verify your daily spend limit right now - retry shortly",
        }) from exc
    if spent + add_micro > cap:
        resets_at = day_start_utc() + timedelta(days=1)
        wait_s = max(1, int((resets_at - datetime.now(timezone.utc).replace(tzinfo=None)).total_seconds()))
        raise ReservationFailed("member_spend_cap_reached", status_code=429, retry_after_s=wait_s, detail={
            "error": "member_spend_cap_reached",
            "message": (f"you have reached your daily spend limit on this team "
                        f"(${ledger.usd(spent):.2f} of ${ledger.usd(cap):.2f} today). It resets at "
                        f"00:00 UTC, in {wait_s // 3600} h {wait_s % 3600 // 60} min. Ask a team "
                        f"admin to raise your limit."),
            "spent_today_micro": spent, "daily_spend_cap_micro": cap,
            "estimated_cost_micro": add_micro,
            "resets_at": resets_at.isoformat() + "Z", "retry_after_s": wait_s,
        })
    return caller.membership.id


def _month_start_utc() -> datetime:
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    return now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)


async def _resolve_tag_budget(db: AsyncSession, org_id: int, dim: str, val: str) -> TagBudget | None:
    """The limit in force for one tag value: its own override, else the dimension's default, else
    none (unlimited — the shipped state, until a team sets a default).

    ONE indexed query for both, so adding defaults costs the call path nothing. A registry row
    (`auto`) is skipped: it exists to make the cardinality check cheap, and treating it as an override
    would mean the default never applied to anything that had ever been called.
    """
    rows = (await db.execute(select(TagBudget).where(
        TagBudget.org_id == org_id, TagBudget.dim == dim,
        TagBudget.val.in_([val, TAG_DEFAULT])))).scalars().all()
    own = next((r for r in rows if r.val == val and not r.auto), None)
    return own or next((r for r in rows if r.val == TAG_DEFAULT), None)


async def _enforce_tag_budgets(caller: Caller, meta: CallMeta, db: AsyncSession,
                               add_micro: int | None = None) -> TagLimits:
    """Refuse a call that breaches a builder-set limit on one of its tags; return whether any
    limit (a spend cap or a call count) applies to one of them, and whether one counts calls.

    Two passes, called from two places. `add_micro is None` is the PRE-FLIGHT pass (blocked status and
    the daily call count), which runs before the idempotency replay so a blocked user can neither take
    a lock nor be served an answer cached before they were blocked. `add_micro` set is the SPEND pass,
    which needs the estimate and therefore runs inside `_platform_reserve`.

    Every declared dimension is evaluated and the FIRST breach in declaration order refuses, so the
    outcome is deterministic when budgets stack.

    THE CAPS ARE SOFT — advisory, not a gate. `ledger.reserve` is exact because the balance is a
    materialized column, so its check and its debit are one conditional UPDATE. A per-tag total is an
    aggregate over rows, so N concurrent calls can each read a compliant figure and together exceed
    the cap; the overshoot is bounded by concurrency × per-call estimate. That is acceptable ONLY
    because the hard gates sit behind this one: the org balance and the platform daily cap. Making it
    exact would need a second materialized authority on spend, reset daily, decremented on release and
    corrected on settle divergence — four new ways to disagree with domain/money, which is the one module
    allowed to move money. Never document these caps to builders as hard limits.
    """
    if not meta.tags:
        return TagLimits(False, False)
    limited = counted = False
    if meta.end_user_cap_micro is not None:
        limited = True
        if add_micro is not None:
            await _enforce_end_user_spend(caller, meta, db, add_micro)
    dims = budget_policy.budget_dims_of(caller.org)
    for dim in dims:
        val = meta.tags.get(dim)
        if not val:
            continue
        try:
            # Registering the value (cardinality bound) happens on the pre-flight pass only; both
            # passes then resolve override → default.
            if add_micro is None:
                result = await budget_policy.tag_budget(
                    db, caller.org_id, dim, val, create=True)
                if result.created:
                    await db.commit()
            row = await _resolve_tag_budget(db, caller.org_id, dim, val)
        except budget_policy.BudgetPolicyError as exc:
            kind = (exc.detail.get("error", "tag_budget_unavailable")
                    if isinstance(exc.detail, dict) else "tag_budget_unavailable")
            raise ReservationFailed(
                kind, status_code=exc.status_code, detail=exc.detail) from exc
        except Exception as exc:  # cannot verify a ceiling ⇒ do not spend
            raise _limit_check_unavailable("tag_budget", "tag_budget_unavailable",
                                           caller.org_id, exc, subject=f"dim={dim}", detail={
                "error": "tag_budget_unavailable", "dim": dim, "val": val,
                "message": "cannot verify this budget right now — retry shortly",
            }) from exc
        if row is None:
            continue
        limited = limited or _limits(row)
        counted = counted or _counts_calls(row)
        if add_micro is None:
            if row.status == "blocked":
                raise ReservationFailed("tag_blocked", status_code=403, detail={
                    "error": "tag_blocked", "dim": dim, "val": val,
                    "message": f"{dim} {val!r} is blocked",
                })
            if row.calls_per_day is not None and row.calls_per_day >= 0:
                # From the LEDGER's tag rows, never CallRecord: audit rows are shed under load, so a
                # count cap would let a burst through exactly when it matters - and CallRecord only
                # carries the PRIMARY dimension, so a cap on any other declared key would never fire.
                used = await _tag_usage(ledger.tag_calls_since, db, caller, dim, val,
                                        day_start_utc())
                if used >= row.calls_per_day:
                    raise ReservationFailed("tag_call_cap_reached", status_code=429, detail={
                        "error": "tag_call_cap_reached", "dim": dim, "val": val,
                        "used_today": int(used), "calls_per_day": row.calls_per_day,
                        "message": f"{dim} {val!r} has used its {row.calls_per_day} calls for today",
                    })
            continue
        for cap, since, period in ((row.daily_cap_micro, day_start_utc(), "day"),
                                   (row.monthly_cap_micro, _month_start_utc(), "month")):
            if cap is None:
                continue
            spent = await _tag_usage(ledger.tag_spent_since, db, caller, dim, val, since)
            if spent + add_micro > cap:
                # Deliberately NOT the org-level 402/429 shape: that one carries the team's balance and
                # a top-up link, and this response is the one a builder renders to their own end user.
                raise ReservationFailed("tag_spend_cap_reached", status_code=429, detail={
                    "error": "tag_spend_cap_reached", "dim": dim, "val": val,
                    "spent_micro": spent, "cap_micro": cap, "period": period,
                    "estimated_cost_micro": add_micro,
                    "message": (f"{dim} {val!r} has reached its spend limit for this {period} "
                                f"(${ledger.usd(spent):g} of ${ledger.usd(cap):g})"),
                })
    return TagLimits(limited, counted)


async def _enforce_end_user_spend(caller: Caller, meta: CallMeta, db: AsyncSession, add_micro: int) -> None:
    cap = meta.end_user_cap_micro
    spent = await _tag_usage(ledger.tag_spent_since, db, caller, END_USER_TAG, str(meta.end_user_id),
                             day_start_utc())
    if spent + add_micro > cap:
        raise ReservationFailed(
            "end_user_spend_cap_reached", status_code=429,
            retry_after_s=seconds_to_midnight(utcnow_naive()), detail={
                "error": "end_user_spend_cap_reached", "spent_micro": spent, "cap_micro": cap,
                "estimated_cost_micro": add_micro,
                "message": (f"this call can cost up to {_exact_usd(add_micro)}, which would pass this end "
                            f"user's spend limit for today ({_exact_usd(spent)} of {_exact_usd(cap)} used)")})


def _exact_usd(micro: int) -> str:
    """Every digit, never an exponent: an end user's limit can be a few micro-dollars."""
    return "$" + f"{micro / 1_000_000:.6f}".rstrip("0").rstrip(".")


async def _tag_usage(read, db: AsyncSession, caller: Caller, dim: str, val: str,
                     since: datetime) -> int:
    try:
        return await read(db, caller.org_id, dim, val, since)
    except Exception as exc:  # cannot verify a ceiling => do not spend
        raise _limit_check_unavailable("tag_budget", "tag_budget_unavailable",
                                       caller.org_id, exc, subject=f"dim={dim}", detail={
            "error": "tag_budget_unavailable", "dim": dim, "val": val,
            "message": "cannot verify this budget right now — retry shortly",
        }) from exc


def _limits(row: TagBudget) -> bool:
    """The row caps spend or counts calls, both read from the tag rows a hold writes."""
    return (row.daily_cap_micro is not None or row.monthly_cap_micro is not None
            or _counts_calls(row))


def _counts_calls(row: TagBudget) -> bool:
    """The row counts calls (`calls_per_day`)."""
    return row.calls_per_day is not None and row.calls_per_day >= 0


_TAG_SPEND_SLOTS = 4
_TAG_SPEND_STATEMENT_TIMEOUT_MS = 2_000
_tag_spend_gate: tuple[object, asyncio.Semaphore] | None = None


def _tag_spend_slots() -> asyncio.Semaphore:
    global _tag_spend_gate
    loop = asyncio.get_running_loop()
    if _tag_spend_gate is None or _tag_spend_gate[0] is not loop:
        _tag_spend_gate = (loop, asyncio.Semaphore(_TAG_SPEND_SLOTS))
    return _tag_spend_gate[1]


async def _check_tag_spend(caller: Caller, meta: CallMeta, held: int) -> bool:
    """The spend pass for a spend-capped tagged call about to take from the allowance, outside
    money admission: at most `_TAG_SPEND_SLOTS` at once per process, each statement capped at
    `_TAG_SPEND_STATEMENT_TIMEOUT_MS`. True once the caps admit the call. False, never waiting,
    when every slot is taken or the database could not answer (checkout included): the call then keeps its own hold,
    whose reserve runs the same pass inside money admission."""
    slots = _tag_spend_slots()
    if slots.locked():
        return False
    async with slots:
        try:
            async with session_maker() as db:
                if db.get_bind().dialect.name == "postgresql":
                    await db.execute(text(
                        f"SET LOCAL statement_timeout = {_TAG_SPEND_STATEMENT_TIMEOUT_MS}"))
                await _enforce_tag_budgets(caller, meta, db, add_micro=held)
        except ReservationFailed as exc:
            if exc.kind not in LIMIT_CHECK_UNAVAILABLE:
                raise
            return False
        except Exception as exc:
            # Checkout and `SET LOCAL` run before the pass's own handlers.
            if not (is_db_busy(exc) or isinstance(exc, DBAPIError)):
                raise
            _limit_check_log.info("tag_spend_check_fell_back org_id=%s error=%s",
                                  caller.org_id, type(exc).__name__)
            return False
    return True


def _purchased_only(endpoint_id: str) -> bool:
    """The endpoint's platform declares `purchased_credit_only` (capabilities.yaml)."""
    catalog = catalog_store.load()
    platform = (catalog.by_id.get(endpoint_id) or {}).get("platform")
    return bool((catalog.platforms.get(platform) or {}).get("purchased_credit_only"))


def _holdless_listed(org_id: int) -> bool:
    """The team's free calls may take no hold (`holdless_free_*`)."""
    settings = get_settings()
    if org_id in settings.holdless_free_excluded_org_ids:
        return False
    return settings.holdless_free_all_orgs or org_id in settings.holdless_free_org_ids


def _holdless_tags(meta: CallMeta, call_ref: str | None) -> bool:
    """The call's tags, sent or pinned, let it go without a hold: none, or none a tag budget
    limits. A limited tag counts its calls from the tag rows a hold writes. A tagged call needs
    its reference, which its tag rows are written under at settle."""
    if not meta.tags:
        return True
    return bool(call_ref) and not meta.tag_limited


async def _holdless_reserve(mk: MarketplaceCall, caller: Caller, meta: CallMeta,
                            call_ref: str | None) -> None:
    """Admit a $0 call without a hold: the daily-cap and member-limit reads, no balance row, no
    money admission. A member already past their limit is refused, as on the hold path."""
    mk.holdless = True  # before any await: a cancel during the cap read has no hold to release
    mk.holdless_tags = (call_ref, dict(meta.tags)) if meta.tags and call_ref else None
    mk.payer_org_id = caller.org_id
    mk.reserved_micro = 0
    mk.reserved_at = time.monotonic()
    team_cap = budget_policy.effective_daily_cap(caller.org) > 0
    member_cap = budget_policy.member_daily_spend_cap(caller.membership, caller.org) is not None
    if team_cap or member_cap:
        try:
            async with session_maker() as db:
                # The member first, as on the hold path: its refusal gives back the member's call slot.
                if member_cap:
                    await _enforce_member_spend_cap(caller, 0, db, reap=False)
                if team_cap:
                    await _enforce_platform_daily_cap(caller, 0, db)
        except ReservationFailed as exc:
            # This call can spend nothing, so a limit that cannot be read admits it.
            if exc.kind not in LIMIT_CHECK_UNAVAILABLE:
                raise
            _limit_check_log.info("limit_check_unavailable_admitted kind=%s org_id=%s",
                                  exc.kind, caller.org_id)


def _allowance_skip(mk: MarketplaceCall, caller: Caller, meta: CallMeta, call_ref: str | None,
                    allowed: bool) -> str | None:
    """Why a call keeps its own hold, or None for a call the team's allowance may pay for: a
    direct, synchronous call on treg's platform key, untagged or (for a team `tagged_listed`) with
    no tag budget counting its calls, by a member with no spend limit, on an endpoint any
    credit may pay for.

    Everything else keeps its own hold, because something reads that hold: a tag row a budget
    counts calls from, a member row written with it, an async task or a routed parent that closes it later, the purchased-credit
    gate. A child call's reference is its parent's plus a `:suffix` (`_child_kind`). A call whose application did
    not allow the allowance (`allowed`) keeps its hold too. A routed child whose root lets its
    children take (`mk.routed_allowance`) is judged as a direct call: its parent finishes its take.
    """
    if not call_ref:
        return "no_call_ref"
    if ":" in call_ref:
        if mk.routed_allowance and _routed_chain(call_ref):
            if meta.tags and meta.tag_limited and allowance_runtime.tagged_listed(caller.org_id):
                # Its take is charged only when the parent closes, so a sibling's spend pass
                # would not count it; a hold is counted at once.
                return "tag_budget"
            return _direct_skip(mk, caller, meta, allowed, deferred_settle=False)
        return _child_kind(call_ref)
    return _direct_skip(mk, caller, meta, allowed)


def _direct_skip(mk: MarketplaceCall, caller: Caller, meta: CallMeta, allowed: bool, *,
                 deferred_settle: bool = True) -> str | None:
    """`_allowance_skip` for a call judged as a direct call; `deferred_settle=False` leaves out
    the deferred-settle rule, which every routed child meets."""
    if not allowed:
        return "not_allowed"
    if (mk.reserved_micro or 0) <= 0:
        return "zero_price"
    if not allowance_runtime.enabled_for(caller.org_id):
        return "allowance_off"
    if meta.tags:
        if not allowance_runtime.tagged_listed(caller.org_id):
            return "tagged"
        if meta.tag_counted:
            return "tag_budget"
    if mk.billed_oauth:
        return "billed_oauth"
    if deferred_settle and mk.deferred is not None:
        return "deferred_settle"
    if mk.async_owner_call_id is not None or mk.async_descriptor:
        return "async"
    if mk.provider in catalog_store.load().trial_pools:
        return "trial_pool"
    if budget_policy.member_daily_spend_cap(caller.membership, caller.org) is not None:
        return "member_spend_cap"
    if _purchased_only(mk.endpoint_id):
        return "purchased_credit_only"
    return None


_ROUTED_SEGMENT = re.compile(r"r\d+(?:\.\d+)*|v\d*|u")


def _routed_chain(call_ref: str | None) -> bool:
    """Every segment after the root is a routed attempt `rN`, a check `v` or an upgrade `u`."""
    segments = (call_ref or "").split(":")[1:]
    return bool(segments) and all(_ROUTED_SEGMENT.fullmatch(s) for s in segments)


def _as_direct(mk: MarketplaceCall, caller: Caller, meta: CallMeta, call_ref: str | None,
               allowed: bool) -> str | None:
    """For a child of a routed call (every segment after the root a routed attempt `rN`, a
    check `v` or an upgrade `u`): what `_allowance_skip` would answer if it were a direct
    call, `eligible` when nothing else keeps it off the allowance. None for any other call."""
    if not _routed_chain(call_ref):
        return None
    return _direct_skip(mk, caller, meta, allowed, deferred_settle=False) or "eligible"


def _child_kind(call_ref: str) -> str:
    """The skip reason of a child call, named by its own `:suffix`: a routed child `:rN`, an
    overflow rung `:overflow`, a hub step `:sN`, or another child (a poll, a verification)."""
    last = call_ref.rsplit(":", 1)[1]
    if last == "overflow":
        return "child_call:overflow"
    if last[:1] in ("r", "s") and last[1:].replace(".", "").isdigit():
        return "child_call:routed" if last[0] == "r" else "child_call:hub_step"
    return "child_call:other"


_SKIP_LOG_EVERY_S = 60.0
# A minute names at most this many teams before it is logged early; the number is the
# allowance's own prune threshold for its per-team maps.
_SKIP_TEAMS_MAX = allowance_runtime._TEAM_STATE_PRUNE_AT
_SKIP_TOP = 5
_skips: dict[tuple[int, str], list] = {}
_skip_totals: dict[str, dict] = {}
_skip_log = get_logger("treg.allowance_skips")


def _note_allowance_skip(org_id: int, reason: str, held_micro: int,
                         as_direct: str | None = None) -> None:
    """Count a listed team's call sent to the exact path, by reason, once its reserve is decided:
    `held_micro` is what the hold it committed reserved, 0 for a call refused or cancelled first.

    Every team counts toward one `allowance_skips` line per reason per minute in this process:
    the calls, the micro-USD they held, how many teams sent them and the teams that held the
    most. A routed child also counts under `as_direct`, the reason it would have had as a
    direct call (`_as_direct`). A team named in `money_allowance_org_ids` also gets its own `allowance_skipped` lines:
    the first at once, then one per reason per minute with the count since the last.
    Diagnostics never fail a call."""
    try:
        now = time.monotonic()
        total = _skip_window(now, org_id, reason)
        total["calls"] += 1
        total["held_micro"] += held_micro
        team = total["orgs"][org_id]
        team[0] += 1
        team[1] += held_micro
        if as_direct is not None:
            direct = total["as_direct"].setdefault(as_direct, [0, 0])
            direct[0] += 1
            direct[1] += held_micro
        if org_id not in get_settings().money_allowance_org_ids:
            return
        entry = _skips.setdefault((org_id, reason), [None, 0])
        entry[1] += 1
        if entry[0] is not None and now - entry[0] < _SKIP_LOG_EVERY_S:
            return
        _skip_log.info("allowance_skipped %s", json.dumps(
            {"org_id": org_id, "reason": reason, "calls": entry[1]}, separators=(",", ":")))
        entry[0], entry[1] = now, 0
    except Exception:  # noqa: BLE001
        pass


def _skip_window(now: float, org_id: int, reason: str) -> dict:
    """The reason's current minute with a row for the team, logging the last one first when the
    minute is up or it already names `_SKIP_TEAMS_MAX` other teams."""
    total = _skip_totals.get(reason)
    if total is not None and (now - total["since"] >= _SKIP_LOG_EVERY_S
                              or (org_id not in total["orgs"]
                                  and len(total["orgs"]) >= _SKIP_TEAMS_MAX)):
        _log_skip_total(now, reason, total)
        total = None
    if total is None:
        total = _skip_totals[reason] = {"since": now, "calls": 0, "held_micro": 0, "orgs": {},
                                        "as_direct": {}}
    total["orgs"].setdefault(org_id, [0, 0])
    return total


def _log_skip_total(now: float, reason: str, total: dict) -> None:
    held = [item for item in total["orgs"].items() if item[1][1] > 0]
    top = sorted(held, key=lambda kv: (-kv[1][1], -kv[1][0], kv[0]))[:_SKIP_TOP]
    _skip_log.info("allowance_skips %s", json.dumps({
        "reason": reason, "calls": total["calls"], "held_micro": total["held_micro"],
        "orgs": len(total["orgs"]), "window_s": round(now - total["since"], 1),
        "top": [[org_id, calls, held] for org_id, (calls, held) in top],
        **({"as_direct": dict(sorted(total["as_direct"].items()))} if total["as_direct"] else {}),
    }, separators=(",", ":")))


async def _schedule_autotopup_after(org_id: int) -> None:
    """Let auto top-up see the balance a committed reservation just moved. The conditional UPDATE
    bypasses any ORM instance, so this reloads the org on its own session, outside every lease.
    The money is committed; a failed read must not fail the call."""
    org = None
    try:
        async with read_session() as read_db:
            org = await read_db.get(Org, org_id)
    except Exception as exc:  # noqa: BLE001
        logging.getLogger("treg.ledger").warning(
            "auto top-up read after reserve failed for org %s: %s", org_id, exc)
    if org is not None:
        billing.maybe_schedule_autotopup(org)


def wallet_and_alternative(mk: MarketplaceCall) -> tuple[str, str]:
    """Whose money a metered call spends, and the line naming the way off that meter."""
    wallet = f"treg's {mk.provider} " + ("app (pay-per-use)" if mk.billed_oauth else "key")
    # For a billed OAuth call "connect your own key" is not the fix: the connection already exists,
    # and the way off the meter is bringing your OWN developer app to /oauth/start.
    alt = (f"  or bring your own {mk.provider} developer app (BYO OAuth) - those calls are never metered"
           if mk.billed_oauth else
           f"  or use your own key: treg connections connect --provider {mk.provider}")
    return wallet, alt


# What a 402 for the balance tells a client to wait before asking again: waiting adds no money,
# but a loop that retries at once is the load this header is there to slow.
INSUFFICIENT_BALANCE_RETRY_AFTER_S = 5
AUTOTOPUP_ON_COMMAND = "treg topup --auto on --threshold 5 --amount 20"
AUTOTOPUP_HOW = ("A team admin can turn it on so the balance refills by itself: on the Billing tab "
                 f"of the dashboard, or with `{AUTOTOPUP_ON_COMMAND}` at a terminal, where it asks "
                 "for consent to the charges. An agent cannot do this alone.")
# A charge attempt this recent may still be adding money, so it is not yet one that holds the next.
_REFILL_RUNNING_S = 60.0
_FAST_LOG_EVERY_S = 60.0
_fast_refusals: list = [0.0, 0, set()]
_fast_log = get_logger("treg.empty_balance")


def _card_on_file(org) -> bool:
    """Whether the team has a saved card, from the caller's snapshot or a team row."""
    return bool(getattr(org, "card_on_file", False) or getattr(org, "stripe_default_pm", None))


def _auto_on(org) -> bool:
    return bool(org.autotopup_enabled and org.autotopup_consented_at)


def _card_idle(org) -> bool:
    """A saved card with auto top-up off by the team's own choice: switching it on ends these
    refusals. A card whose charges switched auto top-up off is not offered."""
    return bool(not _auto_on(org) and _card_on_file(org)
                and not getattr(org, "autotopup_disabled_reason", None) and not keyless_payer.get())


def balance_recovery(org) -> dict:
    """The `recovery` member of a balance refusal, read from the caller's team alone. Turning
    auto top-up on records a team admin's consent to later charges, which the CLI asks for at a
    terminal: it is named for a person, with no command an agent could run unattended."""
    if _card_idle(org):
        return {"action": "enable_autotopup", "needs": "team_admin", "topup_url": "/app#billing",
                "how": AUTOTOPUP_HOW}
    return {"action": "topup", "command": "treg topup"}


def _sees_billing(caller: Caller, meta: CallMeta) -> bool:
    """Whether the refusal may name the state of the team's card: the gate of `GET /billing`, and
    never on a call made for an end user, whose own agent reads the refusal."""
    return role_at_least(caller.role, "admin") and meta.end_user_id is None and not keyless_payer.get()


def _declined_line(org, sees_billing: bool) -> str:
    """The line of a team whose card declines switched auto top-up off. No command: the one that
    turns it on would arm the declined card again."""
    text = autotopup_declined_text(getattr(org, "autotopup_disabled_reason", None))
    if not (text and sees_billing) or _auto_on(org):
        return ""
    return f"  auto top-up:    off. {text} A team admin does this on the Billing tab of the dashboard."


def _auto_on_line(prefs: dict) -> str:
    cap = prefs["monthly_cap_micro"]
    monthly = f" and ${ledger.usd(cap):g}/month" if cap else ""
    return (f"  auto top-up:    on — adds ${ledger.usd(prefs['amount_micro']):g} when the balance "
            f"drops below ${ledger.usd(prefs['threshold_micro']):g}, at most "
            f"{prefs['per_hour']} times per hour{monthly}. Raise the amount or the "
            f"refills per hour if your burn outruns it: treg topup --auto on --amount 50 --per-hour 10")


def _waiting_line(org, prefs: dict | None, sees_billing: bool) -> str:
    """The refusal's line while the time between two automatic charges is not over, else "". Only a
    caller who `_sees_billing` is told that the last charge failed, and how long the wait still is."""
    last = getattr(org, "autotopup_last_attempt_at", None)
    if prefs is None or last is None:
        return ""
    since_s = (utcnow_naive() - last).total_seconds()
    left_s = billing.autotopup_wait_s(org) - since_s
    if since_s < _REFILL_RUNNING_S or left_s <= 0:
        return ""
    if org.autotopup_failures and sees_billing:
        return ("  auto top-up:    on, but the last automatic charge could not be completed (check the card), "
                f"and the next one waits about {math.ceil(left_s / 60)} more minutes.")
    return f"{_auto_on_line(prefs)}\n  next refill:    none can start yet."


def _above_threshold_line(prefs: dict) -> str:
    return ("  auto top-up:    on, but no automatic refill will come for this call: it needs more than the "
            f"${ledger.usd(prefs['threshold_micro']):g} refill threshold, and the balance is not below that "
            "threshold.")


def _held_advice(held: str, required_micro: int, retry_can_pass: bool) -> str:
    dollars = math.ceil(required_micro / 1_000_000)
    or_raise = (f", or raise the refill threshold to ${dollars} or more,"
                if held == "above_threshold" and dollars <= billing.TOPUP_MAX_USD else "")
    retry = ("The call can pass once calls now running finish, or after a manual top-up." if retry_can_pass
             else "Retrying now does not help.")
    return f"{retry} A team admin can top up by hand{or_raise} on the Billing tab of the dashboard."


def _insufficient_balance(mk: MarketplaceCall, auto_on: bool, prefs: dict | None, *,
                          required_micro: int, balance_micro: int, free_micro: int,
                          short: bool, whole_micro: int | None, waiting_line: str = "", declined_line: str = "",
                          sees_billing: bool = True, first_topup: bool = False,
                          card_idle: bool = False, recovery: dict | None = None) -> ReservationFailed:
    """`short` is a shortfall the database confirmed: without it the money may be the team's and
    only out of reach for a moment, so nothing is said about a refill. `whole_micro` is the
    team's money with open holds added back; unread, a retry is not ruled out."""
    wallet, alt = wallet_and_alternative(mk)
    # A team that keeps hitting this by hand is the one that should hear about auto top-up; a team
    # that already has it on needs to know it is the cooldown/cap holding, not a missing card —
    # otherwise the natural reading of "add funds" is that auto top-up is broken.
    held, retry_can_pass = None, whole_micro is None or whole_micro >= required_micro
    if auto_on and short and free_micro >= prefs["threshold_micro"]:
        held, auto_line = "above_threshold", _above_threshold_line(prefs)
    elif auto_on and short and waiting_line:
        held, auto_line = "waiting", waiting_line
    elif auto_on:
        auto_line = _auto_on_line(prefs)
    elif declined_line:
        auto_line = declined_line
    elif card_idle:
        auto_line = f"  auto top-up:    off, and this team has a saved card. {AUTOTOPUP_HOW}"
    elif first_topup:
        auto_line = "  first top-up:   this team has not bought credit yet; add some to keep calling: treg topup"
    elif not sees_billing:
        auto_line = "  auto top-up:    off. A team admin can manage it on the Billing tab of the dashboard."
    else:
        auto_line = f"  auto top-up:    off — refill automatically instead: {AUTOTOPUP_ON_COMMAND}"
    if held:
        auto_line += " " + _held_advice(held, required_micro, retry_can_pass)
    recovery = recovery or {"action": "topup", "command": "treg topup"}
    return ReservationFailed("insufficient_balance", status_code=402, detail={
        "error": "insufficient_balance",
        "message": (f"{mk.endpoint_id} would cost ~${ledger.usd(required_micro):g} on {wallet} "
                    f"and this team's balance is ${ledger.usd(balance_micro):g}.\n"
                    f"  add funds:      {get_settings().public_url}/app#billing\n"
                    f"{auto_line}\n"
                    + alt),
        "balance_micro": balance_micro,
        "estimated_cost_micro": required_micro,
        "topup_url": "/app#billing",
        "autotopup_enabled": auto_on,
        **({"autotopup_held": held, "retry_can_pass": retry_can_pass} if held else {}),
        "recovery": recovery,
        "provider": mk.provider,
        "endpoint_id": mk.endpoint_id,
    }, retry_after_s=max(INSUFFICIENT_BALANCE_RETRY_AFTER_S, empty_balance.ttl_s()))


async def _empty_mark(mk: MarketplaceCall, caller: Caller, meta: CallMeta,
                      charged: int) -> empty_balance.Read:
    """The team's balance-empty mark when it answers this call, else none and the call reserves
    as it always did. It answers only a call the balance refusal is the first answer for: no
    tag (a tag's own limits come first and must not show the team's figures), no member spend
    limit, no daily spend limit on the team, no trial pool, no purchased-credit-only endpoint,
    not a keyless wallet's request; and only for the amount the mark stands for or more."""
    if (charged <= 0 or empty_balance.ttl_s() <= 0 or meta.tags or keyless_payer.get()
            or budget_policy.member_daily_spend_cap(caller.membership, caller.org) is not None
            or budget_policy.effective_daily_cap(caller.org) > 0
            or mk.provider in catalog_store.load().trial_pools
            or _purchased_only(mk.endpoint_id)):
        return empty_balance.Read(None)
    found = await empty_balance.read(caller.org_id)
    if found.mark is not None and charged < found.mark.required_micro:
        return empty_balance.Read(None)
    return found


def _note_fast_refusal(org_id: int) -> None:
    """One `empty_balance_fast_refusals` line a minute in this process: the calls the mark
    answered and how many teams sent them. Diagnostics never fail a call."""
    try:
        now = time.monotonic()
        since, calls, orgs = _fast_refusals
        if calls and now - since >= _FAST_LOG_EVERY_S:
            _fast_log.info("empty_balance_fast_refusals %s", json.dumps(
                {"calls": calls, "orgs": len(orgs), "window_s": round(now - since, 1)},
                separators=(",", ":")))
            calls, orgs = 0, set()
        if not calls:
            since = now
        if len(orgs) < _SKIP_TEAMS_MAX:
            orgs.add(org_id)
        _fast_refusals[:] = [since, calls + 1, orgs]
    except Exception:  # noqa: BLE001
        pass


def _hold_micro(mk: MarketplaceCall) -> int:
    """What this call's hold takes from the balance, margin applied."""
    return ledger.with_margin(mk.held_micro)


def enforce_cost_ceiling(mk: MarketplaceCall) -> None:
    """Refuse a call whose hold would exceed the caller's ceiling. Reads nothing but `mk`."""
    charged = _hold_micro(mk)
    if mk.max_cost_micro is not None and charged > mk.max_cost_micro:
        raise ReservationFailed("route_max_cost", status_code=402, detail={
            "error": "route_max_cost", "endpoint_id": mk.endpoint_id, "provider": mk.provider,
            "max_cost_micro": mk.max_cost_micro, "estimated_cost_micro": charged,
            "message": (f"{mk.endpoint_id} would reserve ~${ledger.usd(charged):g} and "
                        f"the remaining X-Treg-Route-Max-Cost is ${mk.max_cost_micro / 1_000_000:g}; "
                        "nothing was charged for this attempt. Ask for fewer rows/targets or raise the ceiling."),
        })


async def _platform_reserve(mk: MarketplaceCall, caller: Caller, meta: CallMeta = _NO_META,
                            call_ref: str | None = None, *, allow_holdless: bool = False,
                            allow_allowance: bool = False, mark_in_flight: bool = False,
                            retry_short: bool = True, skip_reason: str | None = None,
                            skip_as_direct: str | None = None) -> None:
    """Withhold this call's estimated cost BEFORE a byte goes upstream, and record the hold on `mk`.
    Insufficient balance is a 402 whose body an agent can act on without reading prose.

    `meta` is the caller's parsed X-Treg-Meta bag, passed explicitly rather than hung off `mk`:
    attribution decides who a reselling builder bills, and it belongs to the request, not to the
    endpoint match. The already-parsed object travels, never a bare dict — re-deriving the primary
    dimension here would be a second place that could disagree about who pays.

    `allow_holdless` admits a `holdless_eligible` call of a team `_holdless_listed`, unless it
    holds an Idempotency-Key claim (`mark_in_flight`), without a hold: a $0 reserve and its
    release only queued on the org's balance row. A tagged call goes without one only when
    `_holdless_tags` allows it (its $0 tag rows are then written at settle); otherwise it keeps
    its hold, because the tag rows written with it count toward `calls_per_day`.

    `allow_allowance` lets an eligible call (`_allowance_skip` is None) of a team on the allowance
    (`allowance_runtime.listed`) reserve from the team's allowance counter instead: no hold, no
    balance row. Whenever the allowance cannot serve it, the call takes its own hold below.
    `mark_in_flight` (a call holding an Idempotency-Key claim) first marks the call as running in
    the shared store, the one sign of it a stale claim can read; unmarked, it keeps its hold.
    A hold the balance cannot cover is tried once more (`retry_short`) when the balance covers
    it after all, the team's allowance counter given back to it as needed
    (`allowance_runtime.onto_balance`).

    The hold is the estimate, or the row's declared worst case when that is higher: a settle that
    reads the provider's figure may exceed the estimate, and calls in flight together all passed
    the balance gate already, so only a hold that covers the worst case bounds them."""
    if (allow_holdless and not mark_in_flight and mk.holdless_eligible
            and _holdless_tags(meta, call_ref) and _holdless_listed(caller.org_id)):
        await _holdless_reserve(mk, caller, meta, call_ref)
        return
    mk.holdless, mk.holdless_tags = False, None
    held = mk.held_micro
    charged = _hold_micro(mk)
    mk.payer_org_id = caller.org_id
    mk.reserved_micro = max(0, charged)
    mk.reserved_at = time.monotonic()
    enforce_cost_ceiling(mk)
    # Read before `reserve_in_transaction`: the insufficient-balance path rolls back, and a lazy
    # attribute load while constructing the refusal would otherwise escape the application session.
    auto_on = bool(caller.org.autotopup_enabled and caller.org.autotopup_consented_at)
    prefs = billing.autotopup_prefs(caller.org) if auto_on else None
    first_topup = not auto_on and not caller.org.stripe_customer_id and not keyless_payer.get()
    card_idle, recovery = _card_idle(caller.org), balance_recovery(caller.org)
    sees_billing = _sees_billing(caller, meta)
    waiting_line = _waiting_line(caller.org, prefs, sees_billing)
    declined_line = _declined_line(caller.org, sees_billing)
    mk.allowance_epoch, mk.allowance_marked = None, False
    # Before the allowance, the money queue and the database: a team just refused for at least
    # this much, with nothing credited since, is refused the same way from the mark alone.
    marked = (await _empty_mark(mk, caller, meta, charged) if retry_short
              else empty_balance.Read(None))
    if marked.mark is not None:
        empty_balance.suspect(caller.org_id)
        _note_fast_refusal(caller.org_id)
        raise _insufficient_balance(mk, auto_on, prefs, required_micro=charged,
                                    balance_micro=marked.mark.balance_micro,
                                    free_micro=marked.mark.free_micro or 0,
                                    short=marked.mark.whole_micro is not None,
                                    whole_micro=marked.mark.whole_micro, waiting_line=waiting_line,
                                    declined_line=declined_line, sees_billing=sees_billing,
                                    first_topup=first_topup, card_idle=card_idle, recovery=recovery)
    listed = (retry_short and not keyless_payer.get()
              and allowance_runtime.listed(caller.org_id))
    skip = _allowance_skip(mk, caller, meta, call_ref, allow_allowance) if listed else "unlisted"
    if (skip is None and meta.tags and meta.tag_limited
            and not await _check_tag_spend(caller, meta, held)):
        skip = "tag_spend_busy"
    # Marked before the take: from the take on, the mark is all a stale claim can see of the call.
    if skip is None and mark_in_flight and not await idempotency.mark_in_flight(call_ref):
        skip = "in_flight_unmarked"
    if skip is None:
        before = allowance_runtime.refills(caller.org_id)
        epoch = await allowance_runtime.take(
            caller.org_id, mk.reserved_micro,
            daily_cap_micro=budget_policy.effective_daily_cap(caller.org),
            after_refill=(
                functools.partial(_schedule_autotopup_after, caller.org_id) if auto_on else None))
        if epoch:
            # Recorded on the call before anything else is awaited: a cancel from here on
            # finds the take and returns it.
            mk.call_id, mk.allowance_epoch = call_ref, epoch
            mk.allowance_marked = mark_in_flight
            mk.allowance_tags = dict(meta.tags) or None
        if auto_on and allowance_runtime.refills(caller.org_id) != before:
            await _schedule_autotopup_after(caller.org_id)
        if epoch:
            return
        skip = ("refill_admission_busy" if allowance_runtime.take_met_busy_refill()
                else "take_refused")
        if mark_in_flight:
            await idempotency.clear_in_flight(call_ref)
    # A listed team's call is counted once, when its reserve is decided (`_note_allowance_skip`);
    # a retry after a give-back (`skip_reason`) is counted under the first attempt's reason.
    note = skip if listed else skip_reason
    as_direct = skip_as_direct
    if listed and skip.startswith("child_call:"):
        as_direct = _as_direct(mk, caller, meta, call_ref, allow_allowance)
    noted, committed = note is None, []
    # Loaded inside the session, scheduled only after the lease is gone. The refill task opens
    # its own session and may call Stripe; that work is not part of this reserve.
    refused_org = None
    try:
        with observe_money("reserve", org_id=caller.org_id, call_id=call_ref) as timing:
            # Admit before checkout. The lease covers this session only, including the lazy
            # reaper's releases on the same org; upstream work happens after this returns.
            async with (
                reserve_admission(caller.org_id),
                money_session(session_maker()) as db,
            ):
                mark_money(db, "reserve", org_id=caller.org_id, call_id=call_ref)
                # The builder's own per-tag ceilings first: a refusal that belongs to ONE of their users
                # must not surface as the team-wide balance error, which names the builder's private numbers.
                with timing.phase("preflight"), money_stage(db, "preflight"):
                    await _enforce_tag_budgets(caller, meta, db, add_micro=held)
                    member_id = await _enforce_member_spend_cap(caller, charged, db)
                    # What the hold will take, margin applied, as the day's committed spend counts it.
                    await _enforce_platform_daily_cap(caller, charged, db)
                try:
                    with timing.phase("ledger"):
                        mk.call_id = await ledger.reserve_in_transaction(
                            db, caller.org_id, mk.endpoint_id, held,
                            meta={"tier": "oauth" if mk.billed_oauth else "platform",
                                  "provider": mk.provider, "cost_type": mk.cost_type},
                            tags=meta.tags, call_id=call_ref,
                            purchased_only=_purchased_only(mk.endpoint_id), member_id=member_id)
                except ledger.InsufficientBalance:
                    await db.rollback()
                    # A refused call asks for a refill too, or a team at $0 with auto top-up on would stay
                    # empty, refusing every call. One read by primary key, refusals only; the wait check in
                    # `maybe_schedule_autotopup` keeps it from starting a task per call.
                    if auto_on:
                        mark_money(db, "reserve_refusal_read", org_id=caller.org_id, call_id=call_ref)
                        with money_stage(db, "post_refusal_read"):
                            refused_org = await db.get(Org, caller.org_id)
                    raise
                # A cancellation can reach `commit()` after the database committed;
                # only the session's commit event says the hold exists.
                event.listen(db.sync_session, "after_commit",
                             lambda _session: committed.append(True), once=True)
                with timing.phase("commit"):
                    await db.commit()
        if auto_on:
            await _schedule_autotopup_after(caller.org_id)
    except ledger.PurchasedCreditShort as exc:
        if refused_org is not None:
            billing.maybe_schedule_autotopup(refused_org, refused=True)
        raise ReservationFailed("free_credit_excludes_video", status_code=402, detail={
            "error": "free_credit_excludes_video",
            "message": (f"Free credit does not cover video generation. {mk.endpoint_id} would cost "
                        f"~${ledger.usd(exc.required_micro):g} and this team has "
                        f"${ledger.usd(exc.purchased_micro):g} of credit that can pay for it. "
                        f"Add funds to the team's balance to use it: "
                        f"{get_settings().public_url}/app#billing. Nothing was charged."),
            "balance_micro": exc.balance_micro,
            "purchased_balance_micro": exc.purchased_micro,
            "estimated_cost_micro": exc.required_micro,
            "topup_url": "/app#billing",
            "provider": mk.provider,
            "endpoint_id": mk.endpoint_id,
        }) from exc
    except ReservationFailed as exc:
        # The day's committed spend counts all of the allowance hold, what its counter still
        # offers included: give that back and run every check again.
        # A counter another request has just given back leaves nothing to give, and the day's
        # figure is then lower than the refusal read: read it again before refusing.
        cap = exc.detail if exc.kind == "platform_daily_cap_reached" else None
        if retry_short and isinstance(cap, dict) and allowance_runtime.listed(caller.org_id) and (
                await allowance_runtime.give_back_for_exact_path(
                    caller.org_id,
                    cap["spent_today_micro"] + cap["estimated_cost_micro"] - cap["daily_cap_micro"])
                or await _committed_today(caller.org_id) + cap["estimated_cost_micro"]
                <= cap["daily_cap_micro"]):
            noted = True
            return await _platform_reserve(
                mk, caller, meta, call_ref, allow_holdless=allow_holdless,
                mark_in_flight=mark_in_flight, retry_short=False,
                skip_reason=note, skip_as_direct=as_direct)
        raise
    except ledger.InsufficientBalance as exc:
        # The team's counter may hold what the balance is short of, or another request may just
        # have given it back: `onto_balance` puts it on the balance, or says it is not there.
        onto = (await allowance_runtime.onto_balance_or_short(caller.org_id, exc.required_micro)
                if retry_short else allowance_runtime.Onto(
                    False, shown_micro=await allowance_runtime.shown_when_short(caller.org_id)))
        if onto.moved:
            noted = True
            return await _platform_reserve(
                mk, caller, meta, call_ref, allow_holdless=allow_holdless,
                mark_in_flight=mark_in_flight, retry_short=False,
                skip_reason=note, skip_as_direct=as_direct)
        # Asked only now: a refusal the counter's money prevents must not charge the card.
        if refused_org is not None:
            billing.maybe_schedule_autotopup(refused_org, refused=True)
        empty_balance.suspect(caller.org_id)
        shown = exc.balance_micro if onto.shown_micro is None else onto.shown_micro
        whole = None
        if auto_on and onto.short and (waiting_line or exc.balance_micro >= prefs["threshold_micro"]):
            whole = await allowance_runtime.whole_money(caller.org_id)
        # A store that did not answer this call's read is not asked to write: one wait, not two.
        if onto.short and marked.answered and empty_balance.ttl_s() > 0:
            await empty_balance.remember(caller.org_id, exc.required_micro, shown,
                                         exc.balance_micro, whole)
            # A credit that committed between the confirmation and the write cleared nothing:
            # read the team's money once more, and take the mark back if it now reaches.
            if not await allowance_runtime.still_short(caller.org_id, exc.required_micro):
                await empty_balance.clear([caller.org_id])
        raise _insufficient_balance(mk, auto_on, prefs, required_micro=exc.required_micro,
                                    balance_micro=shown, free_micro=exc.balance_micro,
                                    short=onto.short, whole_micro=whole,
                                    waiting_line=waiting_line, declined_line=declined_line,
                                    sees_billing=sees_billing, first_topup=first_topup,
                                    card_idle=card_idle, recovery=recovery) from exc
    except DBAPIError as exc:
        # The money session's statement_timeout cancelled a statement (57014): the transaction
        # rolled back before its commit, so nothing is held and the provider was not reached.
        if committed or getattr(exc.orig, "sqlstate", None) != "57014":
            raise
        retry_base_s = get_settings().money_admission_retry_after_s
        retry_after_s = random.randint(retry_base_s, 2 * retry_base_s)
        try:
            logging.getLogger("treg.money_admission").warning(
                "money_statement_timeout operation=reserve org_id=%s retry_after_s=%s",
                caller.org_id, retry_after_s)
        except Exception:  # noqa: BLE001 - diagnostics cannot change the refusal
            pass
        raise ReservationFailed("money_statement_timeout", status_code=503, detail={
            "error": "money_statement_timeout",
            "message": ("the team's money writes are slow right now; retry shortly. Nothing was "
                        "reserved or charged."),
        }, retry_after_s=retry_after_s) from exc
    finally:
        if not noted:
            _note_allowance_skip(caller.org_id, note, mk.reserved_micro if committed else 0,
                                 as_direct)
