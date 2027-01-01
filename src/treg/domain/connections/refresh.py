"""OAuth refresh, expiry, and persisted connection-state rules."""

from __future__ import annotations

import asyncio
import hashlib
import json
import time
from asyncio import sleep
from collections import defaultdict
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta, timezone
from time import monotonic
from typing import Protocol

from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from ... import crypto
from ...models import Secret

DEFAULT_TOKEN_URI = "https://oauth2.googleapis.com/token"
_SKEW = 60.0  # refresh this many seconds before actual expiry
# Instagram renews only a token that still works, for 60 days at a time:
# https://developers.facebook.com/docs/instagram-platform/reference/refresh_access_token
_RENEW_EARLY = {"ig_refresh_token": 30 * 86400.0}
_EARLY_RETRY = 3600.0  # wait after an early renewal failed, while the stored token still works
_REJECTED_RETRY = 60.0
_rejected_until: dict[bytes, float] = {}
_early_retry_at: dict[int, float] = {}
_locks: dict[int, asyncio.Lock] = defaultdict(asyncio.Lock)


class OAuthRefreshPort(Protocol):
    def exchange(self, blob: dict) -> Awaitable[dict]: ...


class CredentialPort(Protocol):
    def open(self, secret: Secret) -> Awaitable[str]: ...
    def seal(self, plaintext: str, org_id: int | None) -> Awaitable[str]: ...


def blob_expires_at(blob: dict) -> float | None:
    if "expires_at" in blob:
        try:
            return float(blob["expires_at"])
        except (TypeError, ValueError):
            return None
    if blob.get("expiry"):  # google authorized_user ISO format
        try:
            dt = datetime.fromisoformat(str(blob["expiry"]).replace("Z", "+00:00"))
        except ValueError:
            return None
        if dt.tzinfo is None:  # a naive ISO expiry is UTC, not the server's local tz
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    return None


def is_refreshable(blob: dict) -> bool:
    """Auto mode: the blob carries everything to mint a new token. Otherwise it's MANUAL mode
    (user uploads a token and re-uploads when it expires) and treg just injects it as-is."""
    return all(blob.get(k) for k in ("refresh_token", "client_id", "client_secret"))


def is_stale(blob: dict, skew: float = _SKEW) -> bool:
    exp = blob_expires_at(blob)
    if exp is None:
        return True  # unknown expiry -> refresh to be safe
    return time.time() > exp - skew


def _due(secret_id: int, blob: dict) -> bool:
    """Whether to renew now: at expiry, or weeks before it where the platform needs a live token."""
    if is_stale(blob):
        return True
    early = _RENEW_EARLY.get(blob.get("refresh_grant_type") or "")
    return early is not None and is_stale(blob, early) and time.time() >= _early_retry_at.get(secret_id, 0)


# health_status answers "does this credential work". Expiry answers "how long will it keep
# working" — and for a NON-refreshable token those are different questions with different
# answers. A LinkedIn token at the non-partner tier reports perfectly healthy right up until it
# silently dies at ~60 days, so expiry has to be surfaced on its own or the user gets no warning.

EXPIRING_SOON_DAYS = 7


def expiry_of(blob: dict) -> datetime | None:
    """The token's absolute expiry as a UTC-naive datetime (matching how treg stores timestamps)."""
    ts = blob_expires_at(blob)
    if ts is None:
        return None
    return datetime.fromtimestamp(ts, tz=timezone.utc).replace(tzinfo=None)


def expiry_state(expires_at: datetime | None, refreshable: bool, now: datetime | None = None) -> str:
    """fresh | expiring | expired | unknown.

    A refreshable credential is always `fresh`: treg mints a new access token on demand, so its
    short expiry is an implementation detail the user should never be nagged about. Only a
    credential treg CANNOT renew by itself gets an expiry warning."""
    if refreshable:
        return "fresh"
    if expires_at is None:
        return "unknown"
    now = now or datetime.now(timezone.utc).replace(tzinfo=None)
    if expires_at <= now:
        return "expired"
    if expires_at - now <= timedelta(days=EXPIRING_SOON_DAYS):
        return "expiring"
    return "fresh"


def refreshable_flag(kind: str, plaintext: str) -> bool | None:
    """The `Secret.refreshable` value to store with a credential written as `plaintext`."""
    if kind != "oauth":
        return None
    try:
        return is_refreshable(json.loads(plaintext))
    except (ValueError, TypeError, AttributeError):
        return False


def uploaded_expiry(kind: str, plaintext: str) -> datetime | None:
    if kind != "oauth":
        return None
    try:
        blob = json.loads(plaintext)
        return expiry_of(blob) if isinstance(blob, dict) else None
    except (ValueError, TypeError, OverflowError, OSError):
        return None


def secret_is_refreshable(secret: Secret) -> bool:
    """Whether treg can renew this credential unattended. A non-oauth secret never is."""
    if secret.kind != "oauth":
        return False
    if secret.refreshable is not None:
        return secret.refreshable
    # A row stored before `refreshable` existed is a local Fernet token; every KMS-sealed write
    # records the flag, so this fallback never opens a credential over the network.
    try:
        return is_refreshable(json.loads(crypto.decrypt(secret.value)))
    except Exception:  # noqa: BLE001 — an unreadable blob is reported as not-refreshable, not a 500
        return False


class TokenRejected(ValueError):
    """The OAuth endpoint refused the token request with HTTP 400 or 401."""


def renewal_failed(secret: Secret) -> bool:
    return secret.kind == "oauth" and bool(secret.last_error)


def connection_health(secret: Secret) -> str:
    if renewal_failed(secret) and (secret.health_status == "ok" or grant_revoked(secret)):
        return "invalid"
    return secret.health_status


def connection_detail(secret: Secret) -> str:
    if renewal_failed(secret) and secret.health_status == "ok":
        return "OAuth refresh failed"
    return secret.health_detail


def grant_revoked(secret: Secret) -> bool:
    return renewal_failed(secret) and secret.last_error.endswith(": invalid_grant")


def connection_view(secret: Secret) -> dict:
    """Everything the dashboard/CLI needs about one connection. Returns metadata only — no token
    material — so it is safe to hand to any org member."""
    refreshable = secret_is_refreshable(secret)
    state = expiry_state(secret.expires_at, refreshable)
    return {
        "id": secret.id,
        "name": secret.name,
        "kind": secret.kind,
        "provider": secret.provider,
        "authorization_method": secret.authorization_method or "default",
        "resource_name": secret.resource_name,
        # The single field a UI or agent should act on: this connection will stop working and
        # only a human re-consent can fix it.
        "needs_reconnect": grant_revoked(secret) or state in ("expiring", "expired"),
        "resource_ref": secret.resource_ref,
        "scopes": secret.granted_scopes.split() if secret.granted_scopes else [],
        "health": connection_health(secret),
        "health_detail": connection_detail(secret),
        "refreshable": refreshable,
        "expiry_state": state,
        "expires_at": secret.expires_at.isoformat() if secret.expires_at else None,
        "last_refresh_at": secret.last_refresh_at.isoformat() if secret.last_refresh_at else None,
        "last_error": secret.last_error,
        "owner": secret.owner,
        "created_at": secret.created_at.isoformat(),
    }


PlatformRefresh = Callable[[str, str, dict], dict | None]


def _restore(fresh: dict, stored: dict, keys: tuple[str, ...]) -> dict:
    out = dict(fresh)
    for key in keys:
        if key in stored:
            out[key] = stored[key]
        else:
            out.pop(key, None)
    return out


async def ensure_fresh(
    secret: Secret, db: AsyncSession, port: OAuthRefreshPort, platform: PlatformRefresh | None = None,
    *, credentials: CredentialPort,
) -> None:
    """If `secret` is a stale oauth credential, refresh + persist it before it's used. No-op for
    non-oauth kinds and for still-valid tokens. Raises on a failed refresh (caller decides)."""
    if secret.kind != "oauth":
        return
    blob = json.loads(await credentials.open(secret))
    if not is_refreshable(blob):
        return  # MANUAL mode — inject the uploaded token as-is (user manages freshness)
    if not _due(secret.id, blob):
        return
    if len(_locks) > 512:  # bounded: drop idle (unheld) locks so the map can't grow without limit — a
        for k in [k for k, lk in list(_locks.items()) if not lk.locked()]:  # fresh lock is made on next need
            _locks.pop(k, None)
    async with _locks[secret.id]:
        await db.refresh(secret)  # another worker may have just refreshed it
        old_value = secret.value
        # Opening the credential and asking the token endpoint are external work. End the read
        # transaction first so neither occupies a shared pool slot.
        await db.commit()
        blob = json.loads(await credentials.open(secret))
        if not _due(secret.id, blob):
            return
        fingerprint = hashlib.sha256(old_value.encode()).digest()
        if _rejected_until.get(fingerprint, 0) > monotonic():
            raise TokenRejected(secret.last_error or "OAuth renewal rejected")
        outgoing = platform(secret.provider, secret.authorization_method, blob) if platform else None
        try:
            fresh = await port.exchange(outgoing or blob)
            if outgoing is not None:
                fresh = _restore(fresh, blob, ("client_secret", "token_uri"))
        except Exception as exc:
            if not is_stale(blob):
                _early_retry_at[secret.id] = time.time() + _EARLY_RETRY
                return
            if isinstance(exc, TokenRejected) and secret.provider == "x":
                # X rotates single-use refresh tokens. A competing exchange can win before its write commits.
                await sleep(0.15)
            # Record WHY renewal failed. Without this a revoked refresh_token just 401s on every
            # call forever with nothing on the connection explaining it.
            result = await db.execute(
                update(Secret).where(Secret.id == secret.id, Secret.value == old_value)
                .values(last_error=str(exc)[:300]).execution_options(synchronize_session=False)
            )
            await db.commit()
            await db.refresh(secret)
            if not result.rowcount and secret.value != old_value:
                await db.commit()
                if not is_stale(json.loads(await credentials.open(secret))):
                    return
            if isinstance(exc, TokenRejected):
                now = monotonic()
                if len(_rejected_until) >= 512:
                    for key, until in list(_rejected_until.items()):
                        if until <= now:
                            del _rejected_until[key]
                if len(_rejected_until) < 512:
                    _rejected_until[fingerprint] = now + _REJECTED_RETRY
            raise
        # Cross-process safety: the in-process lock only serializes THIS worker. Write conditionally
        # on the ciphertext we refreshed from, so a second worker that already rotated the
        # refresh_token can't be clobbered with our now-stale token; then reload whichever won.
        sealed = await credentials.seal(json.dumps(fresh), secret.org_id)
        recovered = {}
        if secret.health_status == "invalid" and secret.health_detail.startswith("oauth refresh failed:"):
            recovered = {"health_status": "unknown", "health_detail": "", "health_checked_at": None}
        await db.execute(
            update(Secret).where(Secret.id == secret.id, Secret.value == old_value)
            .values(
                **recovered,
                value=sealed,
                refreshable=is_refreshable(fresh),
                expires_at=expiry_of(fresh),
                last_refresh_at=datetime.now(timezone.utc).replace(tzinfo=None),
                last_error="",
            )
        )
        await db.commit()
        await db.refresh(secret)  # adopt the winning blob (ours or the other worker's) for injection
