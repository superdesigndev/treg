"""Managed API-key storage and lifecycle rules.

The membership remains the authorization source. This module controls only the credential that
resolves to that membership and the safe metadata retained after membership removal.
"""

from __future__ import annotations

import asyncio
import logging
import secrets
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta

from sqlalchemy import or_, update
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

from ... import crypto
from . import session as identity_session
from .emails import is_agent_email, is_machine_email
from ...models import ApiKey, ApiKeyEvent, Membership, User
from ...timeutil import utcnow_naive

DEFAULT_KIND = "default_human"
ADDITIONAL_KIND = "additional_human"
LEGACY_KIND = "legacy_human"
AGENT_KIND = "agent"
ACTIVE = "active"
DISABLED = "disabled"
REVOKED = "revoked"

# Last-used time is display metadata, not an authentication authority. Never update the key row in
# the authentication transaction. Throttle successful writes per generation, also across processes.
_LAST_USED_INTERVAL = timedelta(minutes=5)
_LAST_USED_CACHE_MAX = 4096
_LAST_USED_WRITERS = 1
_last_used_claims: OrderedDict[tuple[int, int], datetime] = OrderedDict()
_last_used_tasks: set[asyncio.Task] = set()
_last_used_gate: tuple[asyncio.AbstractEventLoop, asyncio.Semaphore] | None = None


class RotationConflict(Exception):
    """Another request already claimed the key that this request tried to rotate."""


class StateConflict(Exception):
    """The key left the state a change was decided from before the change was written."""


MANAGED_PREFIX = "treg_"
SAFE_PREFIX_LEN = 12
UNRECOGNIZED_LABEL = "unrecognized"


def mint_secret() -> tuple[str, str, str]:
    """Return plaintext, safe prefix, and SHA-256 hash for a new managed credential."""
    secret = f"{MANAGED_PREFIX}{crypto.new_token()}"
    return secret, secret[:SAFE_PREFIX_LEN], crypto.hash_token(secret)


def refused_credential_label(token: str) -> str | None:
    """What a refused bearer credential may leave on its call row: the `safe_prefix` a managed
    key already shows, or `uid:<id>` (plus its pinned team) for an identity token whose signature
    verifies. Nothing else of a string treg did not issue is kept, so a provider key sent by
    mistake leaves only `unrecognized`; no token leaves None."""
    token = (token or "").strip()
    if not token:
        return None
    if token.startswith(MANAGED_PREFIX) and len(token) > SAFE_PREFIX_LEN:
        return token[:SAFE_PREFIX_LEN]
    claims = identity_session.signed_claims(token)
    if claims is None:
        return UNRECOGNIZED_LABEL
    label = f"uid:{claims['uid']}"
    if org := claims.get("org"):
        label += f" org:{org[:64]}"
    return label


def audit_event(db: AsyncSession, key: ApiKey, actor_email: str, action: str) -> None:
    db.add(ApiKeyEvent(
        org_id=key.org_id,
        key_id=key.id,
        actor_email=actor_email,
        identity_label=key.identity_label,
        action=action,
    ))


async def ensure_default_key(
    db: AsyncSession,
    membership: Membership,
    user: User,
    *,
    created_by: str | None = None,
) -> ApiKey | None:
    """Create the stable signed-key control for a real human membership if it is absent."""
    if user.demo or is_machine_email(user.email):
        return None
    existing = select(ApiKey).where(
        ApiKey.membership_id == membership.id,
        ApiKey.kind == DEFAULT_KIND,
    )
    row = (await db.execute(existing)).scalar_one_or_none()
    if row is not None:
        return row
    row = ApiKey(
        org_id=membership.org_id,
        membership_id=membership.id,
        identity_label=user.email,
        kind=DEFAULT_KIND,
        name="Default key",
        default_generation=1 + secrets.randbelow((1 << 30) - 1),
        state=ACTIVE,
        created_by=created_by or user.email,
        created_at=membership.created_at,
    )
    # Held open until the caller's commit, as in money.topup: releasing a savepoint that is the
    # transaction's first write commits it on SQLite (the driver defers BEGIN).
    nested = await db.begin_nested()
    try:
        db.add(row)
        await db.flush()
    except IntegrityError:
        await nested.rollback()
        winner = (await db.execute(existing)).scalar_one_or_none()
        if winner is None:
            raise
        return winner
    return row


async def register_membership_token(
    db: AsyncSession,
    membership: Membership,
    user: User,
    token: str,
    *,
    created_by: str | None = None,
    name: str | None = None,
    provision_default: bool = True,
) -> ApiKey:
    """Record a plaintext membership token in the managed table without retaining the secret."""
    if provision_default:
        await ensure_default_key(db, membership, user, created_by=created_by)
    key_hash = crypto.hash_token(token)
    existing = (await db.execute(select(ApiKey).where(ApiKey.key_hash == key_hash))).scalar_one_or_none()
    if existing is not None:
        return existing
    agent = is_agent_email(user.email)
    row = ApiKey(
        org_id=membership.org_id,
        membership_id=membership.id,
        identity_label=user.email,
        kind=AGENT_KIND if agent else LEGACY_KIND,
        name=name or ("Agent key" if agent else "Legacy key"),
        key_hash=key_hash,
        state=ACTIVE,
        created_by=created_by or membership.created_by or user.email,
        created_at=membership.created_at,
    )
    db.add(row)
    await db.flush()
    return row


async def active_agent_key(db: AsyncSession, membership_id: int) -> ApiKey | None:
    return (await db.execute(select(ApiKey).where(
        ApiKey.membership_id == membership_id,
        ApiKey.kind == AGENT_KIND,
        ApiKey.state.in_((ACTIVE, DISABLED)),
    ))).scalar_one_or_none()


async def move_state(db: AsyncSession, key: ApiKey, state: str, **times: datetime | None) -> None:
    """Write a state decided from `key` only while the row is still in the state `key` shows, so a
    revoke or rotation committed since it was read is never written over."""
    moved = await db.execute(update(ApiKey).where(ApiKey.id == key.id, ApiKey.state == key.state)
                             .values(state=state, **times))
    if moved.rowcount != 1:
        raise StateConflict


async def _claim_rotation(db: AsyncSession, old: ApiKey, now: datetime) -> None:
    """Atomically revoke and hide one exact row before a replacement is inserted.

    The conditional UPDATE is the cross-process lock. PostgreSQL waits for the winning transaction
    and then returns rowcount 0. SQLite can instead report a busy write; that is also a controlled
    conflict for this operation.
    """
    observed_state = old.state
    try:
        result = await db.execute(
            update(ApiKey).where(
                ApiKey.id == old.id,
                ApiKey.state == observed_state,
                ApiKey.replacement_key_id.is_(None),
            ).values(state=REVOKED, revoked_at=now, deleted_at=now)
            .execution_options(synchronize_session=False)
        )
    except OperationalError as exc:
        detail = str(exc).lower()
        if "locked" in detail or "busy" in detail:
            raise RotationConflict from exc
        raise
    if result.rowcount != 1:
        raise RotationConflict
    old.state = REVOKED
    old.revoked_at = now
    old.deleted_at = now


async def rotate_agent_key(
    db: AsyncSession,
    membership: Membership,
    user: User,
    *,
    actor_email: str,
    expected_key_id: int | None = None,
    sso_org_id: int | None = None,
) -> tuple[str, ApiKey]:
    """Revoke the current agent key and create its one active replacement."""
    old = await active_agent_key(db, membership.id)
    if expected_key_id is not None and (old is None or old.id != expected_key_id):
        raise RotationConflict
    was_disabled = old is not None and old.state == DISABLED
    if old is not None:
        await _claim_rotation(db, old, utcnow_naive())
        audit_event(db, old, actor_email, "rotated")
    secret, prefix, key_hash = mint_secret()
    new = ApiKey(
        org_id=membership.org_id,
        membership_id=membership.id,
        identity_label=user.email,
        kind=AGENT_KIND,
        name=(old.name if old is not None else "Agent key"),
        safe_prefix=prefix,
        key_hash=key_hash,
        state=ACTIVE,
        sso_org_id=sso_org_id,
        created_by=actor_email,
    )
    db.add(new)
    await db.flush()
    if old is not None:
        old.replacement_key_id = new.id
    audit_event(db, new, actor_email, "created" if old is None else "rotation_replacement_created")
    if was_disabled:
        audit_event(db, new, actor_email, "enabled")
    membership.token_hash = key_hash  # compatibility column during the staged migration
    return secret, new


async def rotate_human_key(
    db: AsyncSession,
    old: ApiKey,
    *,
    actor_email: str,
    sso_org_id: int | None = None,
) -> tuple[str, ApiKey]:
    """Atomically rotate one additional human key and return its one-time replacement secret."""
    if old.kind != ADDITIONAL_KIND or old.state != ACTIVE:
        raise RotationConflict
    await _claim_rotation(db, old, utcnow_naive())
    audit_event(db, old, actor_email, "rotated")
    secret, prefix, key_hash = mint_secret()
    new = ApiKey(
        org_id=old.org_id,
        membership_id=old.membership_id,
        identity_label=old.identity_label,
        kind=ADDITIONAL_KIND,
        name=old.name,
        safe_prefix=prefix,
        key_hash=key_hash,
        state=ACTIVE,
        sso_org_id=sso_org_id,
        created_by=actor_email,
    )
    db.add(new)
    await db.flush()
    old.replacement_key_id = new.id
    audit_event(db, new, actor_email, "rotation_replacement_created")
    return secret, new


async def rotate_default_generation(db: AsyncSession, key: ApiKey, *, actor_email: str) -> int:
    """Atomically invalidate one signed Default token without creating another key row."""
    observed_state = key.state
    if key.kind != DEFAULT_KIND or observed_state not in (ACTIVE, DISABLED):
        raise RotationConflict
    generation = key.default_generation
    try:
        result = await db.execute(
            update(ApiKey).where(
                ApiKey.id == key.id,
                ApiKey.kind == DEFAULT_KIND,
                ApiKey.state == observed_state,
                ApiKey.default_generation == generation,
            ).values(default_generation=generation + 1, last_used_at=None)
        )
    except OperationalError as exc:
        detail = str(exc).lower()
        if "locked" in detail or "busy" in detail:
            raise RotationConflict from exc
        raise
    if result.rowcount != 1:
        raise RotationConflict
    audit_event(db, key, actor_email, "default_key_rotated")
    return key.default_generation


async def replace_membership_token(
    db: AsyncSession,
    membership: Membership,
    user: User,
    token: str,
    *,
    actor_email: str,
    name: str = "Legacy key",
) -> ApiKey:
    """Replace a compatibility membership token without leaving its old managed row active."""
    old = None
    if membership.token_hash:
        old = (await db.execute(select(ApiKey).where(
            ApiKey.key_hash == membership.token_hash,
        ))).scalar_one_or_none()
    now = utcnow_naive()
    if old is not None and old.state != REVOKED:
        old.state = REVOKED
        old.revoked_at = now
        audit_event(db, old, actor_email, "rotated")
    membership.token_hash = crypto.hash_token(token)
    new = await register_membership_token(
        db, membership, user, token, created_by=actor_email, name=name,
    )
    if old is not None:
        old.replacement_key_id = new.id
    audit_event(db, new, actor_email, "created" if old is None else "rotation_replacement_created")
    return new


async def revoke_membership_keys(
    db: AsyncSession,
    membership: Membership,
    *,
    actor_email: str,
) -> None:
    """Revoke and detach every key before its membership is removed."""
    now = utcnow_naive()
    rows = (await db.execute(select(ApiKey).where(
        ApiKey.membership_id == membership.id,
    ))).scalars().all()
    for row in rows:
        if row.state != REVOKED:
            row.state = REVOKED
            row.revoked_at = now
            audit_event(db, row, actor_email, "membership_revoked")
        row.membership_id = None


def _writer_gate() -> asyncio.Semaphore:
    """Return a loop-local gate; pytest and embedded apps can use more than one event loop."""
    global _last_used_gate
    loop = asyncio.get_running_loop()
    if _last_used_gate is None or _last_used_gate[0] is not loop:
        _last_used_gate = (loop, asyncio.Semaphore(_LAST_USED_WRITERS))
    return _last_used_gate[1]


LastUsedWriter = Callable[[int, int, datetime], Awaitable[bool]]
_write_last_used: LastUsedWriter | None = None


def configure_last_used_writer(writer: LastUsedWriter) -> None:
    global _write_last_used
    _write_last_used = writer


async def record_last_used(db: AsyncSession, key_id: int, generation: int, seen_at: datetime) -> bool:
    await db.execute(
        update(ApiKey).where(
            ApiKey.id == key_id,
            ApiKey.default_generation == generation,
            or_(
                ApiKey.last_used_at.is_(None),
                ApiKey.last_used_at < seen_at - _LAST_USED_INTERVAL,
            ),
        ).values(last_used_at=seen_at)
    )
    return True


def _release_claim(claim: tuple[int, int], seen_at: datetime) -> None:
    if _last_used_claims.get(claim) is seen_at:
        del _last_used_claims[claim]


async def _run_last_used(claim: tuple[int, int], seen_at: datetime) -> None:
    written = False
    try:
        async with _writer_gate():
            if _write_last_used is not None:
                written = await _write_last_used(*claim, seen_at)
    except Exception as exc:  # noqa: BLE001 - optional metadata must not fail authentication
        logging.getLogger("treg").warning(
            "managed-key last-used update failed for key %s: %s", claim[0], exc,
        )
    finally:
        if not written:
            _release_claim(claim, seen_at)


def last_used_snapshot(key: ApiKey | None) -> tuple[int, int, datetime | None] | None:
    if key is None or key.id is None:
        return None
    return key.id, key.default_generation, key.last_used_at


def touch(usage: tuple[int, int, datetime | None] | None, now: datetime | None = None) -> None:
    """Schedule a bounded, throttled last-used update after authentication has committed."""
    if usage is None or _write_last_used is None:
        return
    key_id, generation, last_used_at = usage
    claim = (key_id, generation)
    seen_at = now or utcnow_naive()
    cutoff = seen_at - _LAST_USED_INTERVAL
    if last_used_at is not None and last_used_at >= cutoff:
        return
    claimed_at = _last_used_claims.get(claim)
    if claimed_at is not None and claimed_at >= cutoff:
        return
    _last_used_claims[claim] = seen_at
    _last_used_claims.move_to_end(claim)
    while len(_last_used_claims) > _LAST_USED_CACHE_MAX:
        _last_used_claims.popitem(last=False)
    try:
        task = asyncio.create_task(_run_last_used(claim, seen_at))
    except RuntimeError:
        _release_claim(claim, seen_at)
        return

    def done(task: asyncio.Task) -> None:
        _last_used_tasks.discard(task)
        if task.cancelled():  # Cancellation can precede the coroutine's first step.
            _release_claim(claim, seen_at)

    _last_used_tasks.add(task)
    task.add_done_callback(done)


async def drain_last_used() -> None:
    """Wait for scheduled writes. Tests and graceful shutdown paths may use this boundary."""
    while _last_used_tasks:
        tasks = tuple(_last_used_tasks)
        await asyncio.gather(*tasks, return_exceptions=True)
        # Remove what was just gathered here: a gather of already-finished tasks returns without
        # yielding, so their queued `discard` callbacks may not have run yet, and a loop keyed on
        # them busy-spins forever with the event loop starved. Same discipline as audit.drain().
        _last_used_tasks.difference_update(tasks)
