"""Paying teams whose own auto top-up settings are refusing their calls, for an operator alert.

A team with auto top-up runs out of balance only when one of its own limits holds the refill: the
monthly cap, the charges-per-hour wait, the wait after a failed charge, the failure limit, a missing
card, or auto top-up switched off. The 402 the agent sees names the setting, but nobody at treg
does. `find_blocked` reads, for each team with a card or a mandate whose balance is below its
threshold and that has bought credit, the refusals of its last two hours and the limit
`attempt_auto_topup` would stop at now. It reads the replica when one is configured, one short
session per team, tried again when the replica interrupts it, writes nothing and moves no money. `choices` fingerprints what only the team
changes (its auto top-up settings, its saved card, its latest manual top-up), so the owner email
(`autotopup_notice`) can tell a team that acted from one that did not.

Out of scope: a team above its threshold whose balance is still below one call's price is refused
with no refill (`above_threshold`) and is not reported.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from typing import TypeVar

from sqlalchemy import case, exists, func, literal_column, or_, text
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

from ..config import get_settings
from ..infra.db import is_connection_lost, is_recovery_conflict, read_session_maker
from ..models import CallRecord, LedgerEntry, Org
from . import billing

log = logging.getLogger(__name__)
_T = TypeVar("_T")

_TOPUP = literal_column("'topup'")
_STATEMENT_TIMEOUT_MS = 20_000
_CONFLICT_WAITS_S = (5, 15, 30)
_SETTLE = literal_column("'settle'")

LIMIT_OFF = "off"
LIMIT_NO_CONSENT = "no_consent"
LIMIT_NO_CARD = "no_card"
LIMIT_FAILURES = "card_failures"
LIMIT_RETRY_WAIT = "retry_wait"
LIMIT_PER_HOUR = "per_hour"
LIMIT_MONTHLY_CAP = "monthly_cap"
LIMIT_REFILL_DUE = "refill_due"


@dataclass
class Blocked:
    org_id: int
    name: str
    owner_email: str
    limit: str
    detail: str
    refused_last_hour: int
    refused_hour_before: int
    spent_last_hour_micro: int
    settled_last_hour: int
    balance_micro: int
    min_refusals: int = 1
    chosen_by_team: bool = False
    choices: str = ""
    disabled_reason: str = ""

    @property
    def posted(self) -> bool:
        """Auto top-up is held against the team's wish. A team that switched it off, or never turned
        it on and pays by hand, chose that and is left to the JSON report."""
        return not self.chosen_by_team

    @property
    def new(self) -> bool:
        """It was not reported the hour before: that hour stayed below the reporting floor."""
        return self.refused_hour_before < self.min_refusals

    def turned_away_micro(self) -> int:
        """Refusals times the team's mean settled price in the last hour: an upper bound on the spend
        refused, since an agent retries a refused call."""
        if not self.settled_last_hour:
            return 0
        return self.refused_last_hour * self.spent_last_hour_micro // self.settled_last_hour


def _usd(micro: int) -> str:
    return f"${micro / 1_000_000:,.2f}"


def blocking_limit(org: Org, *, now: datetime, month_spend_micro: int) -> tuple[str, str]:
    """The guard of `billing.attempt_auto_topup` that holds this team's refill now, in its order,
    with the team's own numbers."""
    prefs = billing.autotopup_prefs(org)
    if not org.autotopup_enabled:
        if org.autotopup_disabled_reason:
            return LIMIT_OFF, f"auto top-up is off ({org.autotopup_disabled_reason})"
        if not org.autotopup_consented_at:
            return LIMIT_OFF, "auto top-up was never turned on (the team pays by hand)"
        return LIMIT_OFF, "auto top-up is off (turned off by the team)"
    if not org.autotopup_consented_at:
        return LIMIT_NO_CONSENT, "no recorded consent for automatic charges"
    if not (org.stripe_customer_id and org.stripe_default_pm):
        return LIMIT_NO_CARD, "no saved card"
    failures = int(org.autotopup_failures or 0)
    if failures >= get_settings().autotopup_max_attempts:
        return LIMIT_FAILURES, f"{failures} failed charges in a row"
    last = org.autotopup_last_attempt_at
    wait = billing.autotopup_wait_s(org)
    if last is not None and (now - last).total_seconds() < wait:
        next_at = (last + timedelta(seconds=wait)).strftime("%H:%M")
        if failures:
            return LIMIT_RETRY_WAIT, f"waiting after {failures} failed charge(s); next try {next_at} UTC"
        per_hour = prefs["per_hour"]
        return LIMIT_PER_HOUR, (f"at most {per_hour} charge(s) per hour of {_usd(prefs['amount_micro'])} "
                                f"(up to {_usd(per_hour * prefs['amount_micro'])} per hour); "
                                f"next {next_at} UTC")
    if billing.autotopup_cap_reached(prefs, month_spend_micro):
        return LIMIT_MONTHLY_CAP, (f"monthly cap: {_usd(month_spend_micro)} of "
                                   f"{_usd(prefs['monthly_cap_micro'])} auto top-up used this month")
    return LIMIT_REFILL_DUE, "a refill is due; no limit holds it"


async def _choices(db, org: Org, *, scan: int = 100) -> str:
    """A digest of what only the team sets: its auto top-up settings, its saved card and its latest
    manual top-up among the last `scan` top-ups. Automatic top-ups are left out, because they go on
    while a refill rate holds the team."""
    metas = (await db.execute(
        select(LedgerEntry.created_at, LedgerEntry.meta)
        .where(LedgerEntry.org_id == org.id, LedgerEntry.kind == _TOPUP)
        .order_by(LedgerEntry.created_at.desc()).limit(scan)
    )).all()
    manual = next((str(at) for at, meta in metas if not (isinstance(meta, dict) and meta.get("auto"))), "")
    parts = (org.autotopup_enabled, org.autotopup_consented_at, org.autotopup_threshold_micro,
             org.autotopup_amount_micro, org.autotopup_max_per_hour, org.autotopup_monthly_cap_micro,
             org.stripe_default_pm, manual)
    return hashlib.sha256(repr(parts).encode()).hexdigest()[:16]


async def _bounded(db) -> None:
    if db.get_bind().dialect.name == "postgresql":
        await db.execute(text(f"SET LOCAL statement_timeout = {_STATEMENT_TIMEOUT_MS}"))


async def find_blocked(*, now: datetime | None = None, min_refusals: int = 20,
                       page: int = 500) -> list[Blocked]:
    """Every team with auto top-up configured, below its threshold and refused for balance at least
    `min_refusals` times in the last hour, worst first."""
    now = now or billing._now()
    s = get_settings()
    threshold = case((Org.autotopup_threshold_micro > 0, Org.autotopup_threshold_micro),
                     else_=billing.usd_to_micro(s.autotopup_default_threshold_usd))
    bought = exists().where(LedgerEntry.org_id == Org.id, LedgerEntry.kind == _TOPUP)
    found: list[Blocked] = []
    last_id = 0
    while True:
        async def candidates(db, after: int = last_id) -> list[Org]:
            return list((await db.execute(
                select(Org).where(
                    Org.id > after,
                    or_(Org.autotopup_consented_at.is_not(None), Org.stripe_default_pm.is_not(None)),
                    Org.balance_micro < threshold, bought,
                ).order_by(Org.id).limit(page)
            )).scalars().all())

        orgs = await _read(candidates)
        if not orgs:
            break
        last_id = orgs[-1].id
        for org in orgs:
            team = await _read(lambda db, org=org: _read_team(db, org, now=now, min_refusals=min_refusals))
            if team is not None:
                found.append(team)
    return sorted(found, key=lambda b: -b.refused_last_hour)


async def _read(query: Callable[[AsyncSession], Awaitable[_T]]) -> _T:
    """Run `query` in a session of its own, and again after each of `_CONFLICT_WAITS_S` when the
    replica cancelled it or closed its connection to go on replaying the primary's WAL. No session
    is open during a wait, and the read never moves to the primary."""
    for wait_s in (*_CONFLICT_WAITS_S, None):
        try:
            async with read_session_maker() as db:
                await _bounded(db)
                return await query(db)
        except Exception as exc:
            if wait_s is None or not (is_recovery_conflict(exc) or is_connection_lost(exc)):
                raise
            log.info("autotopup watch: the replica interrupted a read, trying again in %ds", wait_s)
        await asyncio.sleep(wait_s)
    raise AssertionError("unreachable")


async def _read_team(db: AsyncSession, org: Org, *, now: datetime, min_refusals: int) -> Blocked | None:
    """The team's refusals and the limit behind them; None under the reporting floor."""
    hour, two_hours = now - timedelta(hours=1), now - timedelta(hours=2)
    last_hour, hour_before = (await db.execute(
        select(func.count().filter(CallRecord.created_at >= hour),
               func.count().filter(CallRecord.created_at < hour))
        .where(CallRecord.org_id == org.id, CallRecord.created_at >= two_hours,
               CallRecord.status_code == 402, CallRecord.refused_by == "balance")
    )).one()
    if int(last_hour or 0) < min_refusals:
        return None
    spent, settled = (await db.execute(
        select(func.coalesce(func.sum(LedgerEntry.amount_micro), 0), func.count())
        .where(LedgerEntry.org_id == org.id, LedgerEntry.kind == _SETTLE,
               LedgerEntry.created_at >= hour)
    )).one()
    month = await billing.monthly_autotopup_spend(db, org.id)
    limit, detail = blocking_limit(org, now=now, month_spend_micro=month)
    return Blocked(
        org_id=org.id, name=org.name or org.slug or "", owner_email=await billing.owner_email(db, org.id),
        limit=limit, detail=detail, refused_last_hour=int(last_hour), refused_hour_before=int(hour_before or 0),
        spent_last_hour_micro=-int(spent or 0), settled_last_hour=int(settled or 0),
        balance_micro=int(org.balance_micro or 0), min_refusals=min_refusals,
        chosen_by_team=not org.autotopup_enabled and not org.autotopup_disabled_reason,
        disabled_reason=org.autotopup_disabled_reason or "",
        choices=await _choices(db, org))


def to_json(blocked: list[Blocked]) -> list[dict]:
    return [{**asdict(b), "new": b.new, "turned_away_micro": b.turned_away_micro()} for b in blocked]


def alert(blocked: list[Blocked]) -> str:
    """The operator message: one line per team, the limit first, so whoever reads it can write to
    the owner about that setting."""
    lines = ["Paying teams refused for balance by their own auto top-up settings (last hour, UTC):"]
    for b in blocked:
        since = "new this hour" if b.new else f"{b.refused_hour_before:,} the hour before"
        lines.append(
            f"- {b.name} (team {b.org_id}, owner {b.owner_email or 'unknown'}): {b.limit}: {b.detail}. "
            f"{b.refused_last_hour:,} refusals ({since}); spent {_usd(b.spent_last_hour_micro)} in "
            f"{b.settled_last_hour:,} calls; up to {_usd(b.turned_away_micro())} refused "
            f"(refusals include retries); balance {_usd(b.balance_micro)}")
    lines.append("Reach out to the owner about the named setting; treg changes none of them.")
    return "\n".join(lines)
