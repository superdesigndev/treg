"""Delete one person's account: plan it, then carry out that plan
(docs/context/architecture/super-admin.md, "Deleting an account").

`read_plan` changes nothing and returns a fingerprint of who and which teams go. `execute` refuses
unless the account and every team it takes along are already suspended and the plan still has that
fingerprint, so what is deleted is what was reviewed, and nobody can join or call meanwhile.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from dataclasses import asdict, dataclass, field

from sqlalchemy import delete, func, text, update
from sqlalchemy.exc import DBAPIError
from sqlmodel import select

from ..domain.governance import teams
from ..domain.identity.access import lock_user
from ..domain.identity.emails import is_machine_email
from ..infra import team_guard
from ..infra.db import admin_session_maker
from ..models import (
    ROLE_RANK, AdClickStash, AffiliateClaim, AffiliateLead, ArenaEvaluation, ArenaRun, CallRecord,
    CallUsageDay, CreditBlock, DenyRule, EnterpriseSSO, EnterpriseSSOBlock, EnterpriseSSOIdentity, Invite, LifecycleEmail,
    Membership, OAuthCode, OAuthGrant, OAuthRefresh, Org, Referral, ReferralAffiliateEvent,
    ShowcaseApp, ShowcaseVote, SignupPromoClaim, User, WebArenaRun,
)
from ..timeutil import utcnow_naive
from . import archive_erasure, enterprise_sso, lifecycle_email, showcase

_DEADLINE_S = 120
_LIMITS = {"statement_timeout": "30s", "lock_timeout": "5s", "idle_in_transaction_session_timeout": "60s"}
# Query canceled, lock not available, deadlock: the transaction rolled back and may be tried again.
_RETRYABLE = {"57014", "55P03", "40P01"}

# Every row that is the person's, by the column that names them.
ACCOUNT_ROWS = (
    (DenyRule, "user_id"), (Referral, "referrer_user_id"), (Referral, "referred_user_id"),
    (OAuthCode, "user_id"),
)
# Handled by hand: teams first, whole token families, and the tables only their own module writes.
HANDLED_ROWS = (
    (Membership, "user_id"), (OAuthRefresh, "user_id"), (EnterpriseSSOBlock, "user_id"),
    (EnterpriseSSOIdentity, "user_id"), (ShowcaseVote, "user_id"), (ShowcaseApp, "submitted_by"),
    (LifecycleEmail, "user_id"),
)
# Rows that name the account by number and stay: a once-per-person claim, or a team's own record.
KEPT_ROWS = (
    (SignupPromoClaim, "user_id"), (AffiliateClaim, "user_id"), (ReferralAffiliateEvent, "user_id"),
    (AffiliateLead, "user_id"),
    (ArenaRun, "user_id"), (WebArenaRun, "user_id"), (ArenaEvaluation, "user_id"),
)


class DeletionRefused(Exception):
    """Nothing was deleted. `code` says why; `plan` is the current one."""

    def __init__(self, code: str, message: str, plan: Plan):
        super().__init__(message)
        self.code, self.message, self.plan = code, message, plan


class DeletionUnfinished(Exception):
    """The account and its teams are all still there; the same request may be sent again."""


@dataclass
class Plan:
    user_id: int
    suspended: bool
    # Teams with no other person: deleted with everything in them.
    teams: list[dict] = field(default_factory=list)
    # Teams that stay and lose this member.
    kept_teams: list[dict] = field(default_factory=list)
    # Machine identities that belong only to the deleted teams.
    agent_user_ids: list[int] = field(default_factory=list)
    blockers: list[str] = field(default_factory=list)
    fingerprint: str = ""

    def to_json(self) -> dict:
        return asdict(self)


def _fingerprint(plan: Plan) -> str:
    decided = {
        "user": plan.user_id,
        "teams": [[t["org_id"], [m["user_id"] for m in t["members"]]] for t in plan.teams],
        "kept": [[k["org_id"], k["new_owner_user_id"]] for k in plan.kept_teams],
        "agents": plan.agent_user_ids,
    }
    return hashlib.sha256(json.dumps(decided, sort_keys=True).encode()).hexdigest()[:16]


async def _bounded(db) -> None:
    if db.get_bind().dialect.name == "postgresql":
        for setting, value in _LIMITS.items():
            await db.execute(text(f"SET LOCAL {setting} = '{value}'"))


async def _team(db, org: Org, members: list[tuple[Membership, User]]) -> dict:
    paid = (await db.execute(select(func.coalesce(func.sum(CreditBlock.remaining_micro), 0)).where(
        CreditBlock.org_id == org.id, CreditBlock.stripe_payment_intent.is_not(None)))).scalar_one()
    last_call = (await db.execute(select(CallRecord.created_at).where(CallRecord.org_id == org.id)
                                  .order_by(CallRecord.created_at.desc()).limit(1))).scalar_one_or_none()
    if last_call is None:   # calls from before `callrecord` begins are still counted by day
        last_call = (await db.execute(select(func.max(CallUsageDay.last_at)).where(
            CallUsageDay.org_id == org.id))).scalar_one()
    return {
        "org_id": org.id, "suspended": org.suspended,
        "members": [{"user_id": u.id, "role": m.role, "machine": is_machine_email(u.email)} for m, u in members],
        "paid_credit_micro": int(paid), "stripe_customer_id": org.stripe_customer_id,
        "last_call_at": last_call.isoformat() if last_call else None,
    }


async def _sso_blocker(db, org_id: int) -> str | None:
    sso = await db.get(EnterpriseSSO, org_id)
    if sso is None:
        return None
    if sso.stripe_subscription_id and sso.subscription_status not in {"canceled", "incomplete_expired"}:
        return f"team {org_id} has an active SSO subscription"
    if sso.workos_org_id and sso.workos_cleanup_completed_at is None:
        return f"team {org_id} still has SSO setup to clean up"
    return None


async def _plan(db, user_id: int) -> Plan | None:
    user = await db.get(User, user_id, populate_existing=True)
    if user is None:
        return None
    plan = Plan(user_id=user_id, suspended=user.suspended)
    if user.is_superadmin:
        plan.blockers.append("the account is a super-admin")
    if is_machine_email(user.email):
        plan.blockers.append("the account is a team's machine identity, not a person")
    org_ids = (await db.execute(select(Membership.org_id).where(Membership.user_id == user_id)
                                .order_by(Membership.org_id))).scalars().all()
    machines: set[int] = set()
    for org_id in org_ids:
        members = [tuple(row) for row in (await db.execute(
            select(Membership, User).join(User, User.id == Membership.user_id)
            .where(Membership.org_id == org_id).order_by(Membership.id)
            .execution_options(populate_existing=True))).all()]
        staying = [m for m, u in members if u.id != user_id and not is_machine_email(u.email)]
        if staying:
            heir = None
            if not any(m.role == "owner" for m in staying):
                heir = max(staying, key=lambda m: (ROLE_RANK[m.role], -m.id)).user_id
            plan.kept_teams.append({"org_id": org_id, "new_owner_user_id": heir})
            continue
        org = await db.get(Org, org_id, populate_existing=True)
        plan.teams.append(await _team(db, org, members))
        machines |= {u.id for _, u in members if u.id != user_id}
        if blocker := await _sso_blocker(db, org_id):
            plan.blockers.append(blocker)
    if machines:
        elsewhere = set((await db.execute(select(Membership.user_id).where(
            Membership.user_id.in_(machines),
            Membership.org_id.not_in([t["org_id"] for t in plan.teams])))).scalars())
        plan.agent_user_ids = sorted(machines - elsewhere)
    plan.fingerprint = _fingerprint(plan)
    return plan


async def read_plan(user_id: int) -> Plan | None:
    async with admin_session_maker() as db:
        await _bounded(db)
        return await _plan(db, user_id)


def _check(plan: Plan, fingerprint: str) -> None:
    if plan.fingerprint != fingerprint:
        raise DeletionRefused("plan_changed", "the plan changed since it was read: review it again", plan)
    if plan.blockers:
        raise DeletionRefused("blocked", "; ".join(plan.blockers), plan)
    active = [f"team {t['org_id']}" for t in plan.teams if not t["suspended"]]
    if not plan.suspended:
        active.insert(0, "the account")
    if active:
        raise DeletionRefused("not_suspended", f"suspend {', '.join(active)} first", plan)


async def _delete_account_rows(db, user_id: int) -> None:
    user = await db.get(User, user_id)
    families = select(OAuthRefresh.family_id).where(OAuthRefresh.user_id == user_id)
    family_ids = (await db.execute(families.distinct())).scalars().all()
    if family_ids:
        await db.execute(delete(OAuthRefresh).where(OAuthRefresh.family_id.in_(family_ids)))
        await db.execute(delete(OAuthGrant).where(OAuthGrant.family_id.in_(family_ids)))
    for model, column in ACCOUNT_ROWS:
        await db.execute(delete(model).where(getattr(model, column) == user_id))
    await enterprise_sso.erase_user_links(db, user_id)
    await showcase.erase_user(db, user_id)
    await lifecycle_email.erase_user(db, user_id)
    await db.execute(delete(Invite).where(Invite.email == user.email))
    await db.execute(delete(AdClickStash).where(AdClickStash.email == user.email))
    await db.delete(user)
    await db.flush()


async def _delete_rows(db, plan: Plan, actor: str) -> None:
    for kept in plan.kept_teams:
        membership = (await db.execute(select(Membership).where(
            Membership.org_id == kept["org_id"], Membership.user_id == plan.user_id))).scalar_one()
        await teams.delete_membership(db, membership, actor_email=actor)
        if kept["new_owner_user_id"] is not None:
            await db.execute(update(Membership).where(
                Membership.org_id == kept["org_id"],
                Membership.user_id == kept["new_owner_user_id"]).values(role="owner"))
    await db.flush()
    erased = teams.ErasedArchive()
    for team in plan.teams:
        await teams.cascade_delete_org(await db.get(Org, team["org_id"]), db, erased=erased)
    for user_id in [*plan.agent_user_ids, plan.user_id]:
        await _delete_account_rows(db, user_id)
    await teams.finish_archive_erasure(db, erased)


async def execute(user_id: int, fingerprint: str, *, actor: str) -> Plan | None:
    """Delete the account as planned -> the plan carried out; None when there is no such account.

    Archive objects go first, with no session open, then every row in one bounded transaction. A
    failure in between leaves the account and its teams in place, opted out of the archive, and the
    same request finishes the work."""
    plan = await read_plan(user_id)
    if plan is None:
        return None
    _check(plan, fingerprint)
    team_ids = [t["org_id"] for t in plan.teams]
    if team_ids:
        async with admin_session_maker() as db:
            await db.execute(update(Org).where(Org.id.in_(team_ids), Org.archive_opt_out_at.is_(None))
                             .values(archive_opt_out_at=utcnow_naive()))
            await db.commit()
        for org_id in team_ids:
            await archive_erasure.erase_org(org_id, session_factory=admin_session_maker)
    try:
        async with asyncio.timeout(_DEADLINE_S), admin_session_maker() as db:
            await _bounded(db)
            await lock_user(db, user_id)
            await teams.lock_allowance_holds(db, team_ids + [k["org_id"] for k in plan.kept_teams])
            await team_guard.exclusive_all(db, team_ids, guard=team_guard.AUDIT_GUARD)
            plan = await _plan(db, user_id)
            if plan is None:
                return None
            _check(plan, fingerprint)
            await _delete_rows(db, plan, actor)
            await db.commit()
    except TimeoutError as exc:
        raise DeletionUnfinished("the deletion took too long and was rolled back") from exc
    except DBAPIError as exc:
        if getattr(exc.orig, "sqlstate", None) not in _RETRYABLE:
            raise
        raise DeletionUnfinished("the team's rows were busy and the deletion was rolled back") from exc
    return plan
