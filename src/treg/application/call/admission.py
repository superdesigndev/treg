"""The `call_admission` decision point: an installed policy extension's say before treg's money pays.

Asked only when a handler listens, so a deployment without an extension reads nothing extra. The two
facts it adds (the team's first owner, whether the team kept any credit it bought) are one read on the
session the call already holds, remembered briefly for a paid team. That session is committed either
way: no connection waits on the extension.
A refusal names the remedy, never the rule (docs/context/architecture/policy-extensions.md).
"""
from __future__ import annotations

import time
from collections import OrderedDict
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import and_, exists, not_
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

from ... import policy
from ...config import get_settings
from ...models import CreditBlock, LedgerEntry, Membership, User
from .reserve import wallet_and_alternative
from .resolve import MarketplaceCall, _catalog_endpoint_for
from .types import AuthorizationFailed, CallerSnapshot, Origin


class AdmissionDenied(AuthorizationFailed):
    """A 403 `admission_denied`. `has_paid` decides the remedy, so a routed job's summary of its
    refused candidates offers the same one."""

    def __init__(self, detail: dict, *, has_paid: bool) -> None:
        super().__init__("admission_denied", status_code=403, detail=detail)
        self.has_paid = has_paid


FACTS_TTL_S = 60.0
FACTS_MAX_TEAMS = 4096


@dataclass(frozen=True)
class TeamFacts:
    owner_email: str | None
    has_paid: bool
    owner_source: str = ""


# Paid teams only, by (id, created at) since SQLite gives a deleted team's id out again, as
# (expires at, facts) in the order they were read.
_paid_teams: OrderedDict[tuple[int, datetime | None], tuple[float, TeamFacts]] = OrderedDict()
_now = time.monotonic


async def _team_facts(db: AsyncSession, org_id: int, created_at: datetime | None) -> TeamFacts:
    """The team's facts, at most `FACTS_TTL_S` old for a paid team and fresh for any other, so a
    purchase counts on the next call in every process."""
    now = _now()
    team = (org_id, created_at)
    kept = _paid_teams.get(team)
    if kept is not None and now < kept[0]:
        return kept[1]
    facts = await _read_team_facts(db, org_id)
    _paid_teams.pop(team, None)
    if facts.has_paid:
        _paid_teams[team] = (now + FACTS_TTL_S, facts)
        while len(_paid_teams) > FACTS_MAX_TEAMS:
            _paid_teams.popitem(last=False)
    return facts


async def _read_team_facts(db: AsyncSession, org_id: int) -> TeamFacts:
    first_owner = (select(User.email, User.signup_source).join(Membership, Membership.user_id == User.id)
                   .where(Membership.org_id == org_id, Membership.role == "owner")
                   .order_by(Membership.id).limit(1).subquery())
    owner_email = select(first_owner.c.email).scalar_subquery()
    owner_source = select(first_owner.c.signup_source).scalar_subquery()
    # A top-up Stripe refunded is revoked (money.md "revoke"); only one never revoked counts as paid.
    kept_purchase = exists().where(
        CreditBlock.org_id == org_id, CreditBlock.kind == "purchased",
        not_(exists().where(and_(LedgerEntry.block_id == CreditBlock.id, LedgerEntry.kind == "revoke"))))
    owner, source, paid = (await db.execute(select(owner_email, owner_source, kept_purchase))).one()
    return TeamFacts(owner_email=owner, has_paid=bool(paid), owner_source=source or "")


def reset() -> None:
    """Forget every remembered team (tests)."""
    _paid_teams.clear()


async def admit(db: AsyncSession, mk: MarketplaceCall, caller: CallerSnapshot, origin: Origin) -> None:
    """Return when the call, asked for from `origin`, may spend treg's money; raise
    `AdmissionDenied` when not."""
    if not policy.registry.asks_call_admission:
        return
    facts = await _team_facts(db, caller.org_id, caller.org.created_at)
    await db.commit()
    decision = await policy.registry.call_admission(policy.CallAdmissionContext(
        org_id=caller.org_id,
        user_id=caller.user.id,
        caller_email=caller.user.email,
        owner_email=facts.owner_email,
        org_has_paid=facts.has_paid,
        org_created_at=caller.org.created_at,
        api_key_id=caller.api_key_id,
        endpoint_id=mk.endpoint_id,
        provider=mk.provider,
        platform=str((_catalog_endpoint_for(mk.endpoint_id) or {}).get("platform") or ""),
        funding="billed_oauth" if mk.billed_oauth else "platform",
        estimate_micro=int(mk.estimate_micro or 0),
        client_ip="" if origin.ip == "?" else origin.ip,
        client_asn=origin.asn,
    ))
    if decision is policy.CallDecision.DENY:
        wallet, alt = wallet_and_alternative(mk)
        raise _denied(f"{mk.endpoint_id} can't run on {wallet} for this team", alt, has_paid=facts.has_paid,
                      provider=mk.provider, endpoint_id=mk.endpoint_id)


def routed_refusal(endpoint_id: str, refusals: list[AdmissionDenied], tried: list[dict]) -> AdmissionDenied:
    """Every candidate of a routed job was refused treg's money: the job's refusal, same remedy."""
    return _denied(f"no candidate for {endpoint_id} can run on treg's money for this team",
                   "  or connect your own key for one of the providers tried",
                   has_paid=refusals[0].has_paid, endpoint_id=endpoint_id, tried=tried)


def _denied(subject: str, alt: str, *, has_paid: bool, **fields) -> AdmissionDenied:
    """Adding funds is offered only to a team that kept no credit it bought: a team that did could
    not lift the refusal that way."""
    if has_paid:
        detail = {"error": "own_key_required",
                  "message": f"{subject}. Nothing was charged.\n" + alt.replace("  or ", "  ", 1)}
    else:
        detail = {"error": "funds_required",
                  "message": (f"{subject} until it adds funds. Nothing was charged.\n"
                              f"  add funds:      {get_settings().public_url}/app#billing\n" + alt),
                  "topup_url": "/app#billing"}
    return AdmissionDenied(detail | fields, has_paid=has_paid)
