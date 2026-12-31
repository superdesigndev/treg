"""Team creation and deletion rules, and membership read models."""

import logging
import re
import secrets
import sys
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Literal

from sqlalchemy import delete, exists, func, text, tuple_, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased
from sqlmodel import select

from ... import ratestore
from ...infra import kv, team_guard
from ...models import (
    AgentPayer,
    AgentPayment,
    ShowcaseApp,
    ShowcaseAppEvent,
    ShowcaseAppKey,
    ShowcaseCursor,
    ShowcaseVote,
    ShowcaseWeek,
    AdConversion,
    AffiliateBonus, AffiliateLead,
    ApiKey,
    ApiKeyEvent,
    ApiKeySpendDay,
    CallUsageDay,
    EndpointRefusalHour,
    RoutedCostDay,
    ArchiveEndpointStat,
    ArchiveKey,
    ArchiveKeyOrg,
    ArchiveSnapshot,
    ArenaEvaluation,
    ArenaRun,
    AsyncResourceRecord,
    AsyncTaskRecord,
    Bundle,
    CallRecord,
    CallTask,
    EndUser,
    EndUserJob,
    CapabilityPin,
    CreditBlock,
    DenyRule,
    EnterpriseDirectoryUser,
    EnterpriseSSOAudit,
    EnterpriseSSO,
    EnterpriseSSOBlock,
    EnterpriseSSOIdentity,
    Feedback,
    CallCharge,
    CallComparison,
    CallMark,
    CallReview,
    Media,
    Hold,
    HubListing,
    HubRun,
    HubTool,
    IdempotentCall,
    Invite,
    LedgerEntry,
    MemberSpend,
    Membership,
    OAuthCode,
    OAuthGrant,
    OAuthRefresh,
    Org,
    OrgFlowControlVersion,
    PendingOAuth,
    Project,
    ProviderResource,
    Referral,
    RunRecord,
    SearchLog,
    Secret,
    TagBudget,
    TagSpend,
    TagSpendDay,
    TableDoc,
    TeamDatabase,
    GatewayTeam,
    Tool,
    ToolRequest,
    TrialUsage,
    User,
    WebArenaRun,
)
from ...timeutil import utcnow_naive
from . import archive_objects, call_object_cutoffs, call_object_jobs, call_removals
from ..identity import session as sess
from ..identity import api_keys as managed_keys
from ..identity import mcp_oauth
from ..identity.access import lock_user, membership_by_token, org_by_slug, require_no_memberships, resolve_org
from ..identity.emails import AGENT_DOMAIN, PAYER_DOMAIN


MAX_OWNED_TEAMS = 10


class OwnedTeamLimitReached(Exception):
    """The account already owns the maximum number of teams."""


async def require_owned_team_slot(db: AsyncSession, user_id: int) -> None:
    """Hold the user lock through the ownership insert and its commit. No reservation counter."""
    await lock_user(db, user_id)
    owned = (await db.execute(select(Membership.id).where(
        Membership.user_id == user_id, Membership.role == "owner",
    ).limit(MAX_OWNED_TEAMS))).scalars().all()
    if len(owned) >= MAX_OWNED_TEAMS:
        raise OwnedTeamLimitReached


def slugify(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-") or "org"


INVITE_NS = "invite_send"
MAX_INVITES_PER_DAY = 20


async def take_invite_slot(db: AsyncSession, org_id: int, user_id: int) -> bool:
    """Count one invite against the team's and the inviting account's daily limit, or return False
    with nothing counted. The slot is taken when the caller commits."""
    await ratestore.sweep(db, INVITE_NS)
    return await ratestore.rate_check(
        db, INVITE_NS, [(f"org:{org_id}", MAX_INVITES_PER_DAY), (f"u:{user_id}", MAX_INVITES_PER_DAY)],
        86400, atomic=True)


async def _slug_taken(slug: str, db: AsyncSession) -> bool:
    """Current slugs and retired ones alike: a retired slug still resolves for the team that had it."""
    return (await db.execute(select(Org.id).where(
        (Org.slug == slug) | (Org.previous_slug == slug)).limit(1))).first() is not None


SLUG_NUMBERED_TRIES = 9
_SLUG_ALPHABET = "abcdefghijklmnopqrstuvwxyz0123456789"


def _random_slug(base: str) -> str:
    suffix = "".join(secrets.choice(_SLUG_ALPHABET) for _ in range(6))
    return f"{base[:SLUG_LEN[1] - len(suffix) - 1].rstrip('-')}-{suffix}"


async def unique_slug(base: str, db: AsyncSession) -> str:
    """A free slug in two queries: the base, then base-2 .. base-9, else a random suffix.

    A popular name never costs one query per team that already took it. A slug claimed between
    this check and the insert fails on the unique index, and the caller retries."""
    candidates = [base] + [f"{base}-{i}" for i in range(2, SLUG_NUMBERED_TRIES + 1)]
    taken = set((await db.execute(select(Org.slug).where(Org.slug.in_(candidates)))).scalars()) | set(
        (await db.execute(select(Org.previous_slug).where(Org.previous_slug.in_(candidates)))).scalars())
    for slug in candidates:
        if slug not in taken:
            return slug
    return _random_slug(base)


MAX_ORG_NAME = 80
SLUG_LEN = (3, 40)


# Letters that look like Latin ones in other scripts, and digits that stand in for letters: a name is
# judged by how it READS (`trеg-hub` with a Cyrillic е, `apol1o`).
_LOOKALIKE = str.maketrans({
    "а": "a", "е": "e", "о": "o", "р": "p", "с": "c", "у": "y", "х": "x", "і": "i", "ј": "j", "ѕ": "s",
    "к": "k", "м": "m", "н": "h", "т": "t", "в": "b", "г": "r", "ԁ": "d", "ɡ": "g", "ⅼ": "l",
    "α": "a", "ε": "e", "ο": "o", "ρ": "p", "τ": "t", "υ": "u", "ν": "v", "κ": "k", "ι": "i", "η": "n",
    "0": "o", "1": "l", "3": "e", "4": "a", "5": "s", "7": "t", "$": "s", "@": "a",
})
_KEPT_WORDS = ("official", "verified")


def _reads_as(text: str) -> tuple[list[str], str]:
    """The name as a reader sees it: NFKC-folded, lookalike letters mapped, lowercased; returns its
    words and the words joined with nothing between them."""
    import unicodedata
    s = unicodedata.normalize("NFKC", text or "").lower().translate(_LOOKALIKE)
    words = [w for w in re.split(r"[^a-z0-9]+", s) if w]
    return words, "".join(words)


def reserved_reason(text: str, extra: frozenset[str] | set[str] = frozenset()) -> str | None:
    """Why a team name or slug is reserved, or None. A team's slug is the first half of every hub
    tool id it publishes (`<slug>.<name>`) and the "by <team>" on its pages, so a name that reads as
    treg itself, as official, or as a catalog provider (`extra`, from the catalog) would let a
    stranger's tool pass for ours or theirs (hub simulation runs 2 and 3). Judged as it reads:
    lookalike letters mapped, separators removed, so `trеg-hub`, `t-r-e-g`, `tregg`, `hunter-io`
    and `Hunter.io data` are all caught. Superadmins may still use one."""
    words, joined = _reads_as(text)
    if joined.startswith("treg") or "treg" in words or any(w.startswith("treg") for w in words):
        return f"{text!r} is reserved: names that read as treg itself are kept for treg"
    if any(w.startswith(k) for w in words for k in _KEPT_WORDS):   # a word, so "unverified" passes
        return f"{text!r} is reserved: a team may not call itself official or verified"
    for name in extra:
        exact = name.startswith("=")           # a platform (people, web, ...): only the whole name
        flat = _reads_as(name.lstrip("="))[1]
        if flat and (joined == flat or (not exact and (flat in words or (len(flat) >= 5 and joined.startswith(flat))))):
            return f"{text!r} is reserved: it reads as {name!r}, a provider or platform in the treg catalog"
    return None


async def rename_org(db: AsyncSession, org: Org, *, name: str | None = None, slug: str | None = None,
                     reserved: frozenset[str] | set[str] = frozenset(), allow_reserved: bool = False) -> None:
    """Change a team's display name and/or slug. Caller commits.

    A slug change retires the old slug into ``previous_slug`` so credentials pinned to it keep
    working. Raises ValueError with a user-facing message on bad input or a taken slug."""
    if not allow_reserved:
        for text in (name, slug):
            if text and (why := reserved_reason(text, reserved)):
                raise ValueError(why)
    if name is not None:
        name = name.strip()
        if not name:
            raise ValueError("name must not be empty")
        org.name = name[:MAX_ORG_NAME]
    if slug is not None and slug != org.slug:
        if slug != slugify(slug) or not SLUG_LEN[0] <= len(slug) <= SLUG_LEN[1]:
            raise ValueError(
                f"slug must be {SLUG_LEN[0]}-{SLUG_LEN[1]} lowercase letters, digits or hyphens")
        if slug.startswith("sbx-"):  # the removed landing sandbox's team shape; its rows may remain
            raise ValueError("slug prefix 'sbx-' is reserved")
        if slug != org.previous_slug and await _slug_taken(slug, db):
            raise ValueError("slug is taken")
        org.previous_slug, org.slug = org.slug, slug


async def make_org_membership(
    db: AsyncSession, user: User, name: str, slug_base: str, role: str, webhook_url: str | None = None,
    *, first_team_only: bool = False,
) -> tuple[Org, str]:
    """Create an Org + human Membership with only its signed default credential.

    The non-null legacy column stays empty until its later removal. The returned team-pinned
    identity token preserves the existing create-org response contract without manufacturing a
    second, hash-backed ``legacy_human`` key for a brand-new membership. Caller commits.
    """
    slug = await unique_slug(slug_base, db)
    if role == "owner":
        await require_owned_team_slot(db, user.id)
        if first_team_only:
            await require_no_memberships(db, user.id)
    org = Org(name=name, slug=slug)
    db.add(org)
    await db.flush()
    membership = Membership(
            user_id=user.id, org_id=org.id, role=role,
            token_hash="", webhook_url=webhook_url,
        )
    db.add(membership)
    await db.flush()
    default = await managed_keys.ensure_default_key(db, membership, user)
    token = sess.make_identity(
        user.id, user.token_version, org=org.slug,
        key_generation=default.default_generation if default else None,
        scope=sess.TEAM_SCOPE,
    )
    return org, token


class AgentConflict(Exception):
    """A roster name cannot safely identify one agent in this team."""


def agent_name(org: Org, email: str) -> str:
    """The roster shows the full local part once the original slug is no longer an alias."""
    local = email.split("@", 1)[0]
    for slug in (org.slug, org.previous_slug):
        prefix = f"agent-{slug}-"
        if slug and local.startswith(prefix):
            return local[len(prefix):]
    return local


async def agent_membership(
    db: AsyncSession, org: Org, shown: str, *, created_by: str,
) -> tuple[User, Membership, bool]:
    """Resolve a roster name in this team or create a new identity. Caller commits."""
    target = f"agent-{org.slug}-{shown}@{AGENT_DOMAIN}"
    candidates = {target, f"{shown}@{AGENT_DOMAIN}"}
    if org.previous_slug:
        candidates.add(f"agent-{org.previous_slug}-{shown}@{AGENT_DOMAIN}")
    rows = await db.execute(
        select(User, Membership).join(Membership, Membership.user_id == User.id)
        .where(Membership.org_id == org.id, User.email.in_(candidates))
    )
    matches = [(user, member) for user, member in rows if agent_name(org, user.email) == shown]
    if len(matches) > 1:
        raise AgentConflict("multiple agents have this name. Rotate by exact key ID")
    if matches:
        user, member = matches[0]
        shared = select(Membership.id).where(Membership.user_id == user.id, Membership.org_id != org.id)
        if await db.scalar(select(shared.exists())):
            raise AgentConflict("this agent identity is shared across teams. Rotate by exact key ID")
        return user, member, False

    if await db.scalar(select(User.id).where(User.email == target)) is not None:
        raise AgentConflict("agent name conflicts with an existing identity. Please choose another name")
    user = User(email=target)
    db.add(user)
    await db.flush()
    member = Membership(user_id=user.id, org_id=org.id, token_hash="", created_by=created_by)
    db.add(member)
    await db.flush()
    return user, member, True


async def make_payer_team(db: AsyncSession, network: str, address: str) -> Org:
    """Stage the team of one agent payer wallet on one network
    (docs/context/architecture/agent-payments.md): a machine user on the unroutable payer domain, a
    `member` membership with no token, and the (network, address) binding. No signup credit. A
    wallet whose team was deleted keeps its machine user and gets a new team. Caller commits; a
    concurrent create loses on the `AgentPayer` primary key."""
    email = f"{address}.{re.sub(r'[^a-z0-9]+', '-', network.lower())}@{PAYER_DOMAIN}"
    user = (await db.execute(select(User).where(User.email == email))).scalar_one_or_none()
    if user is None:
        user = User(email=email, onboarded=True)
        db.add(user)
        await db.flush()
    org = Org(name=f"Payer {address[:10]}", slug=await unique_slug(f"payer-{address[2:12]}", db))
    db.add(org)
    await db.flush()
    db.add(Membership(user_id=user.id, org_id=org.id, role="member", token_hash=""))
    db.add(AgentPayer(network=network, address=address, org_id=org.id))
    await db.flush()
    return org


async def visible_orgs(user_id: int, x_treg_token: str, x_treg_org: str, treg_session: str,
                       db: AsyncSession) -> list[dict]:
    """The caller's memberships, narrowed to its one team when it signed in through that team's SSO."""
    orgs = await list_user_orgs(user_id=user_id, x_treg_token=x_treg_token, x_treg_org=x_treg_org, db=db)
    sso_org_id = ((sess.read_identity_claims(x_treg_token) or {}).get("sso_org_id")
                  if x_treg_token else (sess.read_session_claims(treg_session) or {}).get("sso_org_id"))
    return orgs if sso_org_id is None else [org for org in orgs if org["org_id"] == sso_org_id]


async def list_user_orgs(
    *, user_id: int, x_treg_token: str, x_treg_org: str, db: AsyncSession,
) -> list[dict]:
    # Active means the membership token's org, or the browser/identity token's selected org.
    claims = sess.read_identity_claims(x_treg_token) if x_treg_token else None
    if x_treg_token and claims is None:
        membership = await membership_by_token(x_treg_token, db)
        if membership is None or membership.user_id != user_id:
            return []
        current = membership.org_id
        memberships = [membership]
    else:
        if sess.is_default_key(claims) and (claims.get("scope") == sess.TEAM_SCOPE or not x_treg_org):
            org = await org_by_slug(claims["org"], db)
        else:
            org = await resolve_org(x_treg_org, db)
        current = org.id if org else None
        memberships = (
            await db.execute(select(Membership).where(Membership.user_id == user_id))
        ).scalars().all()
    org_ids = [membership.org_id for membership in memberships]
    # Batch org and tool-count reads for the org switcher; per-membership queries make this N+1.
    orgs = {
        org.id: org for org in (await db.execute(
            select(Org).where(Org.id.in_(org_ids))
        )).scalars().all()
    }
    tool_counts = dict((await db.execute(
        select(Tool.org_id, func.count(Tool.id))
        .where(Tool.org_id.in_(org_ids))
        .group_by(Tool.org_id)
    )).all())
    out: list[dict] = []
    for membership in memberships:
        org = orgs.get(membership.org_id)
        if org is None:
            continue
        out.append({
            "org_id": org.id,
            "slug": org.slug,
            "previous_slug": org.previous_slug,
            "name": org.name,
            "role": membership.role,
            "active": org.id == current,
            "demo": org.demo,
            "end_users_enabled": org.end_users_enabled,
            "tool_count": tool_counts.get(org.id, 0),
            "avatar_key": org.avatar_key,
        })
    return out


# Every model carrying an `org_id`, in foreign-key order: LedgerEntry before CreditBlock,
# IdempotentCall before Membership, Membership last.
ORG_SCOPED_MODELS = (
    ArenaEvaluation, ArenaRun, WebArenaRun,
    TableDoc, TeamDatabase, GatewayTeam,
    Tool, Secret, EndUserJob, EndUser, Bundle, PendingOAuth, CallRecord, RunRecord, Invite, DenyRule, Project,
    ApiKeyEvent, ApiKey,
    ApiKeySpendDay,  # the spend rollup: a deleted team's history goes with it
    CallUsageDay,  # the call usage rollup, likewise
    RoutedCostDay,  # the routed cost fold, likewise
    ShowcaseWeek, ShowcaseCursor,  # the /showcase activity rows: a deleted team's go with it
    CapabilityPin,
    OrgFlowControlVersion,  # configuration history belongs to the deleted team
    TagBudget,
    MemberSpend,  # likewise: its rows reference a Hold
    TagSpend,  # before the money tables it attributes: its rows reference a Hold that is about to go
    TagSpendDay,  # the tag spend rollup: a deleted team's history goes with it
    CallCharge,  # calls not yet applied to the blocks that are about to go
    CallTask, AsyncResourceRecord, ProviderResource, AsyncTaskRecord, LedgerEntry, Hold, CreditBlock,
    OAuthCode, OAuthRefresh,   # grants naming a team that no longer exists
    IdempotentCall,            # a remembered answer belongs to the team that paid for it
    ToolRequest,  # attribution rows go with the team; anonymous filings carry no org_id and stay
    Feedback,
    SearchLog,
    HubListing,   # a tool's search listing goes with the team that asked for it
    HubTool,      # a maker's published tools go with the team that owned them
    CallReview,
    CallComparison,  # historical comparisons
    CallMark,
    Media,        # hosted reference files expire on their own; a deleted team's go now
    AdConversion,  # pending Google Ads conversions belong to the team they'd be attributed to
    AffiliateLead,  # the team's affiliate attribution goes with it
    AffiliateBonus,  # and the partner offer's decisions on its payments
    EnterpriseSSOIdentity, EnterpriseSSOBlock, EnterpriseDirectoryUser, EnterpriseSSOAudit, EnterpriseSSO,
    AgentPayment, AgentPayer,  # an agent payer's proofs and its address binding
    Membership,   # last: it is what makes the caller a member of the org being deleted
)


# Tables that name their team with no foreign key (data-model.md, "Call-path tables have no
# foreign key to `org`"). `cascade_delete_org` deletes them through ORG_SCOPED_MODELS and once
# more after the team row is gone, for the rows a call committed while the deletion waited.
ORG_ROWS_WITHOUT_FOREIGN_KEY = (Hold, IdempotentCall, TagSpend, TagSpendDay, LedgerEntry, CallRecord,
                                CallComparison, TrialUsage, RoutedCostDay, EndpointRefusalHour)
# Of those, the tables deleted ONLY in that last pass, under the team's guard: their writers take
# the guard (`EndpointRefusalHour`: the team row) shared before they lock a row, so deleting their
# rows in the walk, before both, would take the two locks in the opposite order and could deadlock.
ORG_ROWS_AFTER_GUARD_ONLY = (TrialUsage, EndpointRefusalHour)
# The tables that hold copies of `callrecord` rows: while its partitioned replacement is prepared, just after
# it took the name (`application/call_record_partitions.py`), and a week that retention has begun to drop,
# whose rows `callrecord` no longer shows. They have no model.
CALL_RECORD_COPIES = ("callrecord_partitioned", "callrecord_legacy")
_CALL_RECORD_COPIES = text(r"""
    SELECT c.relname FROM pg_class c
    WHERE c.relnamespace = (SELECT relnamespace FROM pg_class WHERE oid = to_regclass('callrecord'))
      AND c.relkind IN ('r', 'p') AND (c.relname = ANY(:copies) OR c.relname ~ '^callrecord_w\d{8}$'
      AND NOT EXISTS (SELECT 1 FROM pg_inherits i WHERE i.inhrelid = c.oid AND NOT i.inhdetachpending))
    ORDER BY c.relname""")
# A team deletion holds this transaction advisory lock shared from before its last delete of call
# records to its commit; a copy batch and the drop of an old week hold it exclusive. So a batch
# commits before those deletes read the copies, or reads the call records after the deletion
# committed. A constant no other advisory lock uses.
CALL_RECORD_COPY_LOCK_KEY = 0x63726564


ARCHIVE_PRIVATE_SCOPES = ("org", "conn")


async def call_record_copies(db: AsyncSession) -> list[str]:
    """What must change with a row of `callrecord` that is rewritten or deleted long after it was written.
    None on SQLite. Ask after the statement on `callrecord`: a week that it no longer saw is listed here."""
    if db.get_bind().dialect.name != "postgresql":
        return []
    return list((await db.execute(_CALL_RECORD_COPIES, {"copies": list(CALL_RECORD_COPIES)})).scalars())


async def private_archive_key_ids(db: AsyncSession, org_id: int, *, limit: int | None = None,
                                  after: int = 0) -> list[int]:
    """The archive keys that are the team's own (docs/context/architecture/archive.md, "Opting
    out"): keys under its `org:`/`conn:` scopes. A private key holds only that team's snapshots,
    because only that team ever computes its hash ("Sharing"). Platform-key answers are public
    questions and are never the team's. Ascending by id from `after`, so a bounded pass is
    resumable and a pass that deletes nothing (a count) still moves forward."""
    owned = select(ArchiveSnapshot.key_id).where(
        ArchiveSnapshot.origin_org_id == org_id, ArchiveSnapshot.key_id > after).scalar_subquery()
    rows = await db.execute(
        select(ArchiveKey.id)
        .where(ArchiveKey.scope.in_(ARCHIVE_PRIVATE_SCOPES), ArchiveKey.id > after,
               ArchiveKey.id.in_(owned))
        .order_by(ArchiveKey.id).limit(limit or sys.maxsize))
    return [int(r[0]) for r in rows]


async def archive_mark_hashes(db: AsyncSession, org_id: int, *, limit: int,
                              after: str = "") -> list[str]:
    """The question hashes the team's `ArchiveKeyOrg` marks name, ascending from `after`: one
    page of the table's (org, key_hash) primary key, so a large team's marks are read in bounded
    statements."""
    rows = await db.execute(
        select(ArchiveKeyOrg.key_hash)
        .where(ArchiveKeyOrg.org_id == org_id, ArchiveKeyOrg.key_hash > after)
        .order_by(ArchiveKeyOrg.key_hash).limit(limit))
    return [str(r[0]) for r in rows]


async def sole_public_archive_key_ids(db: AsyncSession, org_id: int,
                                      key_hashes: list[str]) -> list[int]:
    """Of the questions `key_hashes` name, the public keys only this team paid for: marked by it
    and by no other team (archive.md, "Opting out"). A public answer is not the team's, so
    erasure takes these only on request; a question another team also paid for stays.
    Ascending by id."""
    if not key_hashes:
        return []
    other = aliased(ArchiveKeyOrg)
    asked_by_another = exists().where(other.key_hash == ArchiveKey.key_hash, other.org_id != org_id)
    rows = await db.execute(
        select(ArchiveKey.id)
        .where(ArchiveKey.key_hash.in_(key_hashes), ArchiveKey.scope.is_(None), ~asked_by_another)
        .order_by(ArchiveKey.id))
    return [int(r[0]) for r in rows]


async def still_sole_public(db: AsyncSession, org_id: int, key_ids: list[int]) -> list[int]:
    """The `key_ids` that are still public and that no other team has paid for since they were
    found. The team's own mark is not required: another erasure may already have deleted it."""
    if not key_ids:
        return []
    other = aliased(ArchiveKeyOrg)
    asked_by_another = exists().where(other.key_hash == ArchiveKey.key_hash, other.org_id != org_id)
    rows = await db.execute(
        select(ArchiveKey.id)
        .where(ArchiveKey.id.in_(key_ids), ArchiveKey.scope.is_(None), ~asked_by_another)
        .order_by(ArchiveKey.id))
    return [int(r[0]) for r in rows]


async def archive_keys_of_questions(db: AsyncSession, org_id: int,
                                    key_hashes: list[str]) -> tuple[list[int], list[str]]:
    """Of the questions `key_hashes` name, (the keys no other team has paid for, the hashes
    another team's `ArchiveKeyOrg` mark still holds). A private key is never marked by another
    team, so it is always in the first list; a public one another team also paid for stays, as
    in `sole_public_archive_key_ids`. Ascending."""
    if not key_hashes:
        return [], []
    other = aliased(ArchiveKeyOrg)
    asked_by_another = exists().where(other.key_hash == ArchiveKey.key_hash, other.org_id != org_id)
    rows = (await db.execute(
        select(ArchiveKey.id, ArchiveKey.key_hash, asked_by_another.label("shared"))
        .where(ArchiveKey.key_hash.in_(key_hashes)).order_by(ArchiveKey.id))).all()
    return ([int(r.id) for r in rows if not r.shared],
            sorted(str(r.key_hash) for r in rows if r.shared))


async def still_unshared(db: AsyncSession, org_id: int, key_ids: list[int]) -> list[int]:
    """The `key_ids` no other team has paid for since they were found, public or private."""
    if not key_ids:
        return []
    other = aliased(ArchiveKeyOrg)
    asked_by_another = exists().where(other.key_hash == ArchiveKey.key_hash, other.org_id != org_id)
    rows = await db.execute(
        select(ArchiveKey.id).where(ArchiveKey.id.in_(key_ids), ~asked_by_another)
        .order_by(ArchiveKey.id))
    return [int(r[0]) for r in rows]


async def erase_org_archive_marks_on(db: AsyncSession, org_id: int, key_hashes: list[str]) -> int:
    """Delete the team's own `ArchiveKeyOrg` marks on the given questions in `db` (no commit)
    -> marks deleted. Other teams' marks are untouched."""
    if not key_hashes:
        return 0
    result = await db.execute(delete(ArchiveKeyOrg).where(
        ArchiveKeyOrg.org_id == org_id, ArchiveKeyOrg.key_hash.in_(key_hashes)))
    return int(result.rowcount or 0)


async def archive_snapshots_under(db: AsyncSession, key_ids: list[int]) -> dict[str, int]:
    """content hash -> how many snapshots under `key_ids` carry it. Read-only: what an erasure
    of those keys would remove, for a dry run."""
    if not key_ids:
        return {}
    rows = await db.execute(
        select(ArchiveSnapshot.content_hash, func.count())
        .where(ArchiveSnapshot.key_id.in_(key_ids)).group_by(ArchiveSnapshot.content_hash))
    return {str(h): int(n) for h, n in rows}


async def archive_mark_count(db: AsyncSession, org_id: int) -> int:
    """How many `ArchiveKeyOrg` marks tie the team to questions it paid for."""
    return int((await db.execute(
        select(func.count()).select_from(ArchiveKeyOrg).where(ArchiveKeyOrg.org_id == org_id)
    )).scalar_one())


async def archive_bodies_only_under(db: AsyncSession, key_ids: list[int]) -> set[str]:
    """The content hashes that only snapshots under `key_ids` point at: the bodies that become
    orphans once those keys go. Bodies are content-addressed and deduplicated across keys, so a
    hash some other key's snapshot shares is not in the set. One anti-join, so the hash list
    never travels back into a query as parameters."""
    if not key_ids:
        return set()
    other = aliased(ArchiveSnapshot)
    shared = exists().where(other.content_hash == ArchiveSnapshot.content_hash,
                            other.key_id.not_in(key_ids))
    rows = await db.execute(
        select(ArchiveSnapshot.content_hash).distinct()
        .where(ArchiveSnapshot.key_id.in_(key_ids), ~shared))
    return set(rows.scalars().all())


@dataclass
class ErasedArchive:
    """What a transaction's archive deletes still owe, for `finish_archive_erasure`."""
    # Every object-stored body the deleted snapshots named. One left because another key had it may
    # lose that key at the same moment, its deleter still seeing these rows; one already deleted
    # may have been uploaded again for a snapshot that went here.
    objects: set[str] = field(default_factory=set)
    # endpoint -> snapshots, kept bodies, kept bytes, keys to subtract
    totals: dict[str, list[int]] = field(default_factory=dict)


async def erase_archive_rows(db: AsyncSession, org_id: int, key_ids: list[int] | None = None, *,
                             erased: ErasedArchive | None = None) -> int:
    """Delete the team's archive rows in `db` (no commit) -> keys deleted.

    The `ArchiveKeyOrg` marks tying the team to questions it paid for go in one idempotent
    statement; the keys (default: every private key of the team, else the given ones) go with
    their snapshots and request shapes, and the endpoint running totals move with them. The
    totals are taken from what THIS statement deleted (`RETURNING`), never from a count read
    beforehand: two erasers on the same rows (the sweep and an owner delete, two instances in a
    rolling deploy) would otherwise both subtract, and only one of them deleted. The bytes an
    object store holds for those snapshots are the application's to remove BEFORE this
    (application/archive_erasure.py): a row that outlives a failed object delete is what lets the
    next pass retry, a deleted row would leave the object behind for good. `erased`: as in
    `erase_archive_keys`."""
    await db.execute(delete(ArchiveKeyOrg).where(ArchiveKeyOrg.org_id == org_id))
    if key_ids is None:
        key_ids = await private_archive_key_ids(db, org_id)
    return await erase_archive_keys(db, key_ids, erased=erased)


# Marks per locking read and delete in `erase_archive_marks`.
MARK_CHUNK = 500


async def erase_archive_marks(db: AsyncSession, key_hashes: list[str], *,
                              unpaid_since: datetime) -> int:
    """Delete every team's `ArchiveKeyOrg` mark on the given questions not paid for since
    `unpaid_since`, in `db` (no commit) -> marks deleted. Only for keys deleted in the same
    transaction (archive row retention): a mark outliving its key would price a re-recorded
    question as a repeat, except a mark a team paid for meanwhile, which that team did pay for.

    Marks are locked `FOR UPDATE SKIP LOCKED` in (org_id, key_hash) order, the order settles lock
    them in, `MARK_CHUNK` at a time, and only those are deleted: a mark a settle holds is left to
    that settle instead of waited for."""
    deleted = 0
    for start in range(0, len(key_hashes), MARK_CHUNK):
        chunk = key_hashes[start:start + MARK_CHUNK]
        while True:
            pairs = (await db.execute(
                select(ArchiveKeyOrg.org_id, ArchiveKeyOrg.key_hash)
                .where(ArchiveKeyOrg.key_hash.in_(chunk), ArchiveKeyOrg.last_call_at < unpaid_since)
                .order_by(ArchiveKeyOrg.org_id, ArchiveKeyOrg.key_hash)
                .limit(MARK_CHUNK)
                .with_for_update(skip_locked=True))).all()
            if not pairs:
                break
            result = await db.execute(delete(ArchiveKeyOrg).where(
                tuple_(ArchiveKeyOrg.org_id, ArchiveKeyOrg.key_hash).in_([tuple(p) for p in pairs])))
            deleted += int(result.rowcount or 0)
            if len(pairs) < MARK_CHUNK:
                break
    return deleted


async def erase_archive_keys(db: AsyncSession, key_ids: list[int], *,
                             erased: ErasedArchive | None = None) -> int:
    """Delete the given keys with their snapshots in `db` (no commit) -> keys deleted. Marks are
    untouched. The endpoint running totals move by what the statements returned: here, or, given
    `erased`, when the caller finishes it (`finish_archive_erasure`)."""
    if not key_ids:
        return 0
    # Snapshots first (they reference the key and, through `body_of`, each other within a key).
    gone = (await db.execute(
        delete(ArchiveSnapshot).where(ArchiveSnapshot.key_id.in_(key_ids))
        .returning(ArchiveSnapshot.key_id, ArchiveSnapshot.body_storage,
                   ArchiveSnapshot.body.is_not(None), ArchiveSnapshot.size_bytes,
                   ArchiveSnapshot.content_hash))).all()
    keys_gone = (await db.execute(
        delete(ArchiveKey).where(ArchiveKey.id.in_(key_ids))
        .returning(ArchiveKey.id, ArchiveKey.endpoint_id))).all()
    endpoint_of = {int(key_id): endpoint_id for key_id, endpoint_id in keys_gone}
    # Running totals (archive.md, "The running totals"): atomic column arithmetic, like the pruner.
    per_endpoint: dict[str, list[int]] = {}
    for endpoint_id in endpoint_of.values():
        per_endpoint.setdefault(endpoint_id, [0, 0, 0, 0])[3] += 1
    for key_id, storage, has_body, size, _ in gone:
        endpoint_id = endpoint_of.get(int(key_id))
        if endpoint_id is None:          # its key went in another eraser's statement
            continue
        acc = per_endpoint.setdefault(endpoint_id, [0, 0, 0, 0])
        acc[0] += 1
        if storage is not None or bool(has_body):
            acc[1] += 1
            acc[2] += int(size or 0)
    if erased is None:
        await _subtract_archive_totals(db, per_endpoint)
    else:
        erased.objects |= {r.content_hash for r in gone if r.body_storage in ("r2", "both")}
        for endpoint_id, moved in per_endpoint.items():
            before = erased.totals.get(endpoint_id, (0, 0, 0, 0))
            erased.totals[endpoint_id] = [a + b for a, b in zip(before, moved, strict=True)]
    return len(keys_gone)


async def _subtract_archive_totals(db: AsyncSession, totals: dict[str, list[int]]) -> None:
    # In endpoint order, as `archive.flush_stats` takes the same rows, so the two cannot deadlock.
    for endpoint_id, (n_snaps, n_bodies, n_bytes, n_keys) in sorted(totals.items()):
        await db.execute(
            update(ArchiveEndpointStat).where(ArchiveEndpointStat.endpoint_id == endpoint_id)
            .values(snapshots=ArchiveEndpointStat.snapshots - n_snaps,
                    bodies_kept=ArchiveEndpointStat.bodies_kept - n_bodies,
                    kept_bytes=ArchiveEndpointStat.kept_bytes - n_bytes,
                    keys=ArchiveEndpointStat.keys - n_keys))


async def finish_archive_erasure(db: AsyncSession, erased: ErasedArchive) -> None:
    """Move the running totals and record the objects, in `db` (no commit). Call it once, after
    the transaction's last archive row is deleted: both take rows that other writers hold or wait
    for while they hold archive rows, so a transaction that still needs one could deadlock."""
    await _subtract_archive_totals(db, erased.totals)
    await archive_objects.record(db, erased.objects)


async def lock_allowance_holds(db: AsyncSession, org_ids: Sequence[int]) -> dict:
    """Take the hold guards of teams about to be deleted exclusive, then lock their allowance
    holds, before any of their queued call charges is deleted: the guard is the first thing the
    charge writer takes. Deleting a charge first, a writer that holds the guard and is writing
    that charge again would wait on the delete while the deletion waits on the guard.

    Guards in the order of the teams' ids, then one statement in the order of the holds' ids.
    A caller that deletes several teams in one transaction calls this once for all of them,
    first: another deletion of several teams takes them in the same orders.
    Returns each locked hold's `created_at` by team."""
    ids = sorted({f"allowance:{org_id}" for org_id in org_ids})
    if not ids:
        return {}
    await team_guard.exclusive_all(db, org_ids, guard=team_guard.HOLD_GUARD)
    return {org_id: created_at for org_id, created_at in (await db.execute(
        select(Hold.org_id, Hold.created_at).where(Hold.id.in_(ids)).order_by(Hold.id)
        .with_for_update())).all()}


async def _retire_allowance_counter(org_id: int, hold_created_at) -> None:
    """End the shared store's counter of a deleted team's allowance hold. The counter is keyed
    by the team's number and admits calls by itself; left behind, it would go on admitting them
    with no hold, for a database that gives the number to a new team as well. Before the
    delete commits: a deletion rolled back afterwards finds its counter emptied, and the next
    refill rebuilds it."""
    if not kv.configured():
        return
    epoch = (hold_created_at - datetime(1970, 1, 1)) // timedelta(microseconds=1)
    if await kv.store().allowance_retire(org_id, epoch, 24 * 3600 * 1000) is None:
        logging.getLogger("treg.ledger").error(
            "allowance counter of deleted org %s was not retired: the store did not answer", org_id)


async def cascade_delete_org(org: Org, db: AsyncSession, *, erased: ErasedArchive | None = None) -> None:
    """Delete every org-scoped row, then the org. Does not commit.

    What its archive rows still owe is settled at the end. A caller that deletes several teams in
    one transaction passes one `erased` for all of them and finishes it itself, after the last
    (`finish_archive_erasure`).

    THE one way a team leaves the database - owner delete, admin force-delete and the onboarding
    demo reset all come through here. Do not grow a private copy of this
    list."""
    # Before any row of the walk is locked: a `callrecord` writer holding this guard commits
    # first, and the walk and the last pass take its rows; a later one leaves them out.
    await team_guard.exclusive(db, org.id, guard=team_guard.AUDIT_GUARD)
    # OAuthGrant names its mutable team `current_org_id` to distinguish family authority from the
    # immutable `OAuthRefresh.org_id` provenance. A family can name this team on EITHER side: after
    # a move, only a retired provenance row still names the former team. Deleting just that row
    # destroys the replay evidence while leaving the live family authorised elsewhere, so a stolen
    # old token becomes "unknown" instead of revoking every descendant. Revoke the union of both
    # paths; preserving historical provenance across team deletion would need a nullable/soft FK.
    authority_grants = (await db.execute(select(OAuthGrant).where(
        OAuthGrant.current_org_id == org.id))).scalars().all()
    provenance_families = (await db.execute(select(OAuthRefresh.family_id).where(
        OAuthRefresh.org_id == org.id))).scalars().all()
    family_ids = {grant.family_id for grant in authority_grants} | set(provenance_families)
    if family_ids:
        # Delete the WHOLE family, including rows issued under other teams. Keeping only the live
        # destination token would be exactly the partial revocation that reuse detection forbids.
        for token in (await db.execute(select(OAuthRefresh).where(
            OAuthRefresh.family_id.in_(family_ids)))).scalars().all():
            await db.delete(token)
        grants = (await db.execute(select(OAuthGrant).where(
            OAuthGrant.family_id.in_(family_ids)))).scalars().all()
    else:
        grants = []
    for grant in grants:
        await db.delete(grant)
    # Referral names the team it credited as `referred_org_id`, not `org_id`, so neither the list
    # above nor a column-name walk sees it. The guard test walks FOREIGN KEYS to `org` instead, and
    # this line plus the OAuthGrant block above are its two hand-handled exceptions.
    for referral in (await db.execute(select(Referral).where(
            Referral.referred_org_id == org.id))).scalars().all():
        await db.delete(referral)
    # HubRun names the team that CALLED as `caller_org_id` (the foreign key) and the maker only
    # by number: a caller's runs go with the caller; a maker's deletion leaves callers' traces.
    for run in (await db.execute(select(HubRun).where(HubRun.caller_org_id == org.id))).scalars().all():
        await db.delete(run)
    # The team's /showcase entries go with it, with their history, votes and key links (their
    # keys point at the entry, not the team, so the walk below would not reach them). Their public
    # pictures become unreferenced files; nothing names them any more.
    for app in (await db.execute(select(ShowcaseApp).where(ShowcaseApp.org_id == org.id))).scalars().all():
        for child in (ShowcaseVote, ShowcaseAppEvent, ShowcaseAppKey):
            for r in (await db.execute(select(child).where(child.app_id == app.id))).scalars().all():
                await db.delete(r)
        await db.flush()
        await db.delete(app)
    await db.flush()
    held = await lock_allowance_holds(db, [org.id])
    if org.id in held:
        await _retire_allowance_counter(org.id, held[org.id])
    for model in ORG_SCOPED_MODELS:
        await db.execute(delete(model).where(model.org_id == org.id))
    # The archive keys no foreign key at the team (an own answer's reach is its KEY's scope), so
    # the FK walk in the guard test never sees these rows; they are the team's all the same. A
    # deletion that should also clear the object store runs `archive_erasure.erase_org` first.
    owed = ErasedArchive() if erased is None else erased
    await erase_archive_rows(db, org.id, erased=owed)
    # Waits for every fold past its team check and keeps new ones out, so the last pass below
    # takes what they wrote.
    await team_guard.exclusive(db, org.id)
    await db.delete(org)
    await db.flush()
    # PostgreSQL's DELETE of the team row waits for every transaction that updated it (a reserve,
    # a refill) and lets nothing update it after; the walk's deletes of holds and queued charges
    # waited likewise for every settle or fold that had claimed one. A row such a transaction
    # wrote after the walk read its table committed before this point, and none can come after
    # it, so one more pass leaves nothing of the team behind.
    if db.get_bind().dialect.name == "postgresql":
        # Before the last delete of call records, whichever table a batch copies into. Waits for the
        # batch in flight, whose rows the deletes below then see; until this transaction ends
        # another batch only tries the lock and lets go of everything it holds, so no cycle.
        await db.execute(text("SELECT pg_advisory_xact_lock_shared(:key)"),
                         {"key": CALL_RECORD_COPY_LOCK_KEY})
    for model in ORG_ROWS_WITHOUT_FOREIGN_KEY:
        await db.execute(delete(model).where(model.org_id == org.id))
    # Nothing else removes the team's calls from these. Here, after the guard, with the call records
    # they copy.
    for name in await call_record_copies(db):
        await db.execute(text(f"DELETE FROM {name} WHERE org_id = :org_id"), {"org_id": org.id})
    await call_removals.record_team(db, org.id)
    # Its call objects: no row leads to them any more, so a worker lists and deletes them.
    await call_object_jobs.drop_team(db, org.id)
    now = utcnow_naive()
    await call_object_cutoffs.erase_before(db, org.id, now, again_at=now + call_object_jobs.DELETE_AGAIN_AFTER)
    if erased is None:
        await finish_archive_erasure(db, owed)


async def drop_member_deny_rules(db: AsyncSession, user_id: int, org_id: int | None = None) -> int:
    """Delete the member-scoped rules that named a member/agent who is going away - the caller they
    were written for no longer exists, so the rule can never fire again. Left behind, they show up in
    the Policy table as a row naming a user id the team can no longer see or clean up. Mirrors how
    `delete_project` sweeps the id it deletes out of every `project_access`.

    `org_id` set = that org only (the member left THIS team but may still be in others). `org_id`
    None = every org, for when the USER row itself is deleted - `DenyRule.user_id` is a foreign key,
    so a surviving rule would dangle, which Postgres rejects outright (SQLite does not enforce it by
    default, which is why only a real deployment would have shown this). Every path that deletes a
    User row must call this first: member removal, leave, agent revoke, admin user delete AND the
    onboarding demo reset.

    ORG-wide rules (`user_id` NULL) are untouched: they are about the team, not about one caller.
    The caller commits - this only stages the deletes, so it composes with the removal itself."""
    q = select(DenyRule).where(DenyRule.user_id == user_id)
    if org_id is not None:
        q = q.where(DenyRule.org_id == org_id)
    stale = (await db.execute(q)).scalars().all()
    for rule in stale:
        await db.delete(rule)
    return len(stale)


async def count_owners(db: AsyncSession, org_id: int) -> int:
    """Serialize departures and demotions so two owners cannot both be the last to leave."""
    owners = await db.scalars(select(Membership.id).where(
        Membership.org_id == org_id, Membership.role == "owner",
    ).order_by(Membership.id).with_for_update())
    return len(owners.all())


class LastOwner(Exception):
    """The only remaining owner cannot leave their team."""


async def delete_membership(
    db: AsyncSession, membership: Membership, *, actor_email: str = "",
    on_owner: Literal["delete", "keep", "leave"] = "delete",
) -> bool:
    """Delete one membership and the caller-scoped state that has no meaning without it.

    The explicit IdempotentCall delete keeps SQLite tests honest even though their fast schema does
    not enforce foreign keys. The database FK also cascades as the invariant backstop, so a future
    membership-removal door cannot turn token revocation into a 500 by forgetting this helper.
    Return False if the membership is gone or protected. The caller commits.
    """
    await lock_user(db, membership.user_id)
    membership = await db.scalar(select(Membership).where(
        Membership.id == membership.id, Membership.user_id == membership.user_id,
        Membership.org_id == membership.org_id, Membership.created_at == membership.created_at,
    ).execution_options(populate_existing=True))
    if membership is None:
        return False
    if membership.role == "owner":
        if on_owner == "keep":
            return False
        if on_owner == "leave" and await count_owners(db, membership.org_id) <= 1:
            raise LastOwner
    await mcp_oauth.retire_membership_grants(db, membership.user_id, membership.org_id)
    user = await db.get(User, membership.user_id)
    await managed_keys.revoke_membership_keys(db, membership, actor_email=(
        actor_email or (user.email if user is not None else membership.created_by)
    ))
    await db.execute(delete(IdempotentCall).where(
        IdempotentCall.membership_id == membership.id))
    await drop_member_deny_rules(db, membership.user_id, membership.org_id)
    await db.delete(membership)
    return True


async def ensure_sso_membership(db: AsyncSession, user: User, org_id: int) -> tuple[Membership, bool]:
    """Join an authenticated SSO user to a team as a member; caller commits."""
    membership = (await db.execute(select(Membership).where(
        Membership.org_id == org_id, Membership.user_id == user.id,
    ))).scalar_one_or_none()
    if membership is not None:
        return membership, False
    membership = Membership(user_id=user.id, org_id=org_id, role="member", token_hash="")
    db.add(membership)
    await db.flush()
    await managed_keys.ensure_default_key(db, membership, user)
    return membership, True
