"""Phase B — credential health: periodically prove every credential and alert its owner.

`run_all` is triggered on demand (POST /health/run) and by a Render Cron. For each tool it:
  1. refreshes any oauth secret (a failed refresh = invalid), then
  2. runs the tool's optional probe ({method, path, expect_status}) with the credential injected.
It records status (unknown | ok | invalid) on each secret, and webhooks the owners of invalid ones.
The runner reuses the SAME refresh path as the live call (oauth.ensure_fresh) — one source of truth.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta

import httpx
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

from . import oauth, oauth_providers
from .infra import credential_cipher
from .config import get_settings
from .infra.upstream import injectors, pathsegment
from .infra.upstream.ssrf import AddressLookupTimedOut as AddressLookupTimedOut, host_is_public as host_is_public, host_is_public_async as host_is_public_async, pinned_transport as pinned_transport, safe_webhook_url, url_host_is_public
from .domain.connections.team_secrets import select_team_secrets
from .models import Invite, Membership, PendingOAuth, Secret, Tool, User
from .timeutil import utcnow_naive

OAUTH_PENDING_TTL_MIN = 30  # an in-flight OAuth connect (holds an encrypted client_secret + a CSRF state) expires after this


_RANK = {"ok": 0, "unknown": 1, "invalid": 2}  # severity order for worst-status-wins within a run


def _mark(secret: Secret, status: str, detail: str, when: datetime) -> None:
    secret.health_status = status
    secret.health_detail = detail
    secret.health_checked_at = when


def _view(s: Secret) -> dict:
    # Expiry rides alongside status because they answer different questions. A credential treg
    # cannot renew itself reports `ok` right up to the moment it dies; without the expiry fields
    # the only warning a user gets is the first failed call.
    refreshable = oauth.secret_is_refreshable(s)
    return {
        "secret_id": s.id,
        "name": s.name,
        "owner": s.owner,
        "kind": s.kind,
        "status": s.health_status,
        "detail": s.health_detail,
        "checked_at": s.health_checked_at.isoformat() if s.health_checked_at else None,
        "provider": s.provider,
        "refreshable": refreshable,
        "expiry_state": oauth.expiry_state(s.expires_at, refreshable),
        "expires_at": s.expires_at.isoformat() if s.expires_at else None,
    }


def needs_reconnect(s: Secret) -> bool:
    """A credential heading for silent death: treg can't renew it and it's expiring or gone.

    This is the LinkedIn shape (no refresh_token at the non-partner tier, ~60-day access token).
    Nothing in the probe path catches it — the token is valid until it abruptly isn't."""
    if s.kind != "oauth":
        return False
    return oauth.expiry_state(s.expires_at, oauth.secret_is_refreshable(s)) in ("expiring", "expired")


_QUOTA_REASONS = frozenset({
    "quotaExceeded", "dailyLimitExceeded", "rateLimitExceeded", "userRateLimitExceeded",
})
_QUOTA_DOMAINS = frozenset({"youtube.quota", "usageLimits"})


def _is_quota_error(body: bytes) -> bool:
    """True when a 403 body is a Google/YouTube quota refusal, not an auth failure."""
    try:
        data = json.loads(body)
    except Exception:  # noqa: BLE001
        return False
    err = data.get("error") if isinstance(data, dict) else None
    if not isinstance(err, dict):
        return False
    for item in err.get("errors") or []:
        if not isinstance(item, dict):
            continue
        if item.get("reason") in _QUOTA_REASONS:
            return True
        if item.get("domain") in _QUOTA_DOMAINS:
            return True
    return False


async def _probe(tool: Tool, smap: dict[int, Secret], client: httpx.AsyncClient) -> tuple[str, str]:
    hc = tool.health_check or {}
    headers: dict[str, str] = {}
    params: list = []
    url = f"{tool.base_url.rstrip('/')}/{str(hc.get('path', '')).lstrip('/')}"
    path_values: dict[str, str] = {}
    try:
        for b in tool.bindings:
            s = smap.get(b["secret_id"])  # a dangling binding (secret deleted) → skip, don't KeyError
            if s is None:
                continue
            raw = credential_cipher.opened(s)
            # a bad binding must not 500 the run
            injectors.inject(headers, params, b, raw, path_values=path_values)
            if proof := oauth_providers.connection_appsecret_proof(s, b, raw, url):
                params = [(k, v) for (k, v) in params if k != "appsecret_proof"] + [("appsecret_proof", proof)]
        # Merge onto the URL rather than passing params=: httpx REPLACES a URL's existing query
        # string whenever params is given (even an empty list), which would silently strip a probe
        # path's own query — e.g. YouTube's ?part=id&mine=true — and fail a healthy credential.
        probe_url = httpx.URL(pathsegment.fill(url, path_values))
        for k, v in params:
            probe_url = probe_url.copy_add_param(k, v)
        if get_settings().proxy_ssrf_check and not await url_host_is_public(probe_url):
            return "unknown", "probe refused: host resolves to a non-public address"
        r = await client.request(hc.get("method", "GET"), probe_url, headers=headers, timeout=15.0)
    except (ValueError, KeyError, IndexError, AttributeError) as exc:
        return "invalid", f"injection failed: {exc}"  # a bad binding IS a credential/config problem
    except Exception as exc:  # noqa: BLE001 — transport/timeout says nothing about the credential
        return "unknown", f"probe unreachable: {exc}"
    expect = hc.get("expect_status")
    if expect:
        return ("ok" if r.status_code == expect else "invalid"), f"probe HTTP {r.status_code}"
    if r.status_code < 400:
        return "ok", f"probe HTTP {r.status_code}"
    if r.status_code >= 500 or r.status_code == 429:  # upstream down / rate-limited ≠ bad credential
        return "unknown", f"probe HTTP {r.status_code}"
    if r.status_code == 403 and _is_quota_error(r.content):
        return "unknown", "provider quota exceeded"
    return "invalid", f"probe HTTP {r.status_code}"  # 4xx (401/403/other) = credential/config problem


async def gc_expired_invites(db: AsyncSession, org_id: int) -> int:
    """Delete expired invites in an org (their codes can never be accepted). Caller commits.
    Runs opportunistically when invites are listed and periodically in the health run."""
    now = utcnow_naive()
    rows = (await db.execute(select(Invite).where(Invite.org_id == org_id))).scalars().all()
    n = 0
    for inv in rows:
        exp = inv.expires_at
        if exp is not None and (exp.replace(tzinfo=None) if exp.tzinfo else exp) < now:
            await db.delete(inv)
            n += 1
    return n


async def gc_stale_pending_oauth(db: AsyncSession, org_id: int) -> int:
    """Delete in-flight OAuth connects older than the TTL — each holds an encrypted client_secret and
    an otherwise-indefinitely-valid CSRF `state`. Caller commits."""
    cutoff = utcnow_naive() - timedelta(minutes=OAUTH_PENDING_TTL_MIN)
    rows = (await db.execute(select(PendingOAuth).where(PendingOAuth.org_id == org_id))).scalars().all()
    n = 0
    for p in rows:
        ca = p.created_at
        if ca is not None and (ca.replace(tzinfo=None) if ca.tzinfo else ca) < cutoff:
            await db.delete(p)
            n += 1
    return n


async def run_all(db: AsyncSession, client: httpx.AsyncClient, org_id: int | None = None) -> dict:
    now = utcnow_naive()
    secret_q, tool_q = select_team_secrets(), select(Tool)
    if org_id is not None:  # scope the run to one org (the caller's) — no cross-tenant leakage
        secret_q = secret_q.where(Secret.org_id == org_id)
        tool_q = tool_q.where(Tool.org_id == org_id)
    secrets = {s.id: s for s in (await db.execute(secret_q)).scalars().all()}
    tools = (await db.execute(tool_q)).scalars().all()
    evaluated: set[int] = set()

    def apply(s: Secret, sid: int, status: str, detail: str) -> None:
        if s.kind == "param":  # a param (project id, org id…) is config, not a credential — no verdicts
            return
        if sid in evaluated and _RANK[status] <= _RANK.get(s.health_status, 1):
            return
        _mark(s, status, detail, now)
        evaluated.add(sid)

    with credential_cipher.call_scope():  # each credential opens once per run
        for tool in tools:
            # One bad tool (a malformed health_check, a weird binding, a decrypt error) must NEVER 500 the
            # whole batch — a health run has to be resilient. Isolate each tool; on an unexpected error mark
            # its secrets "unknown" (a runner problem, not proof the credential is bad) and keep going.
            try:
                smap = {sid: secrets[sid] for b in tool.bindings
                        if (sid := b.get("secret_id")) is not None and sid in secrets}
                if any(oauth_providers.is_paused(s.provider) for s in smap.values()):
                    # Paused on this deployment: no refresh, no probe, no verdict. The provider would
                    # fail every check, and the connection must be intact when the pause is lifted.
                    continue
                await db.commit()  # credentials open over the network: hold no transaction
                await credential_cipher.open_for_call(smap.values())
                oauth_bad = False
                for sid, s in smap.items():
                    if s.kind == "oauth":
                        try:
                            await oauth.ensure_fresh(s, db, client)
                        except AddressLookupTimedOut as exc:
                            apply(s, sid, "unknown", f"oauth refresh not attempted: token endpoint {exc}")
                            oauth_bad = True
                        except Exception as exc:  # noqa: BLE001
                            apply(s, sid, "invalid", f"oauth refresh failed: {exc}")
                            oauth_bad = True
                if oauth_bad:
                    continue  # a dead credential can't pass a probe; already flagged
                await db.commit()
                await credential_cipher.open_for_call(smap.values())  # a value the refresh replaced
                hc = tool.health_check if isinstance(tool.health_check, dict) else None  # ignore a malformed hc
                if hc and hc.get("path") is not None:
                    status, detail = await _probe(tool, smap, client)
                    for sid, s in smap.items():
                        apply(s, sid, status, detail)
                else:
                    for sid, s in smap.items():
                        if s.kind == "oauth":
                            apply(s, sid, "ok", "oauth refresh ok")  # refresh succeeded above (won't downgrade a probe-fail)
                        # non-oauth without a probe can't be validated without calling — leave as-is
            except Exception as exc:  # noqa: BLE001 — contain the blast radius to this one tool
                for b in tool.bindings:
                    sid = b.get("secret_id")
                    if sid in secrets:
                        apply(secrets[sid], sid, "unknown", f"health check errored: {str(exc)[:120]}")
            # Persist THIS tool's verdicts before moving on — so the whole sweep isn't one long transaction
            # holding a DB connection idle across every slow probe (bad for Postgres). expire_on_commit=False
            # keeps the in-memory objects usable for the worst-status-wins logic in later iterations.
            await db.commit()

    # A secret no longer bound to any tool carries a frozen verdict about a binding that's gone —
    # reset it to "unknown" so /health and /admin/health don't report a permanently-stale ok/invalid.
    bound_ids = {b.get("secret_id") for tool in tools for b in tool.bindings}
    for sid, s in secrets.items():
        if sid not in bound_ids and sid not in evaluated and s.health_status != "unknown":
            _mark(s, "unknown", "no longer bound to any tool", now)

    if org_id is not None:
        await gc_expired_invites(db, org_id)  # periodic cleanup of dead invite codes
        await gc_stale_pending_oauth(db, org_id)  # and abandoned OAuth connects
    await db.commit()
    # Notify/report only what THIS run actually checked — a secret marked invalid in a past run but
    # no longer bound to any tool would otherwise be re-alerted on every run, forever.
    invalid = [secrets[sid] for sid in evaluated if secrets[sid].health_status == "invalid"]
    # Expiry is swept over EVERY oauth secret, not just the ones a tool probe touched: a credential
    # can be unbound, unprobed, and perfectly healthy while still days from dying. That is exactly
    # the case the probe path cannot see.
    expiring = [s for s in secrets.values()
                if needs_reconnect(s) and not oauth_providers.is_paused(s.provider)]
    await _notify(invalid, db, client)
    return {
        "checked": len(evaluated),
        "invalid": [_view(s) for s in invalid],
        "expiring": [_view(s) for s in expiring],
        "all": [_view(s) for s in secrets.values()],
    }


async def _notify(invalid: list[Secret], db: AsyncSession, client: httpx.AsyncClient) -> None:
    """Best-effort: POST invalid credentials to the owner's per-org webhook. Never raises.

    The webhook now lives on the owner's Membership in the secret's org, so group by
    (org_id, owner) and resolve that membership's webhook_url.
    """
    if not invalid:
        return
    groups: dict[tuple[int | None, str], list[dict]] = {}
    for s in invalid:
        groups.setdefault((s.org_id, s.owner), []).append(_view(s))
    for (org_id, owner), items in groups.items():
        webhook = None
        user = (await db.execute(select(User).where(User.email == owner))).scalar_one_or_none()
        if user is not None:
            # A webhook_url is typically set only on the owner's PERSONAL-org membership at
            # registration (team memberships carry none), so search ALL their memberships,
            # preferring the one in this org.
            mems = (await db.execute(select(Membership).where(Membership.user_id == user.id))).scalars().all()
            mems.sort(key=lambda m: 0 if m.org_id == org_id else 1)
            for m in mems:
                if safe_webhook_url(m.webhook_url):
                    webhook = m.webhook_url
                    break
        if webhook is None:
            # Owner has LEFT the org entirely — fall back to any current org-owner's webhook so an
            # invalid credential is never left un-alerted.
            for om in (await db.execute(select(Membership).where(
                Membership.org_id == org_id, Membership.role == "owner"
            ))).scalars().all():
                if safe_webhook_url(om.webhook_url):
                    webhook = om.webhook_url
                    break
        if webhook is None:
            continue
        try:
            if get_settings().proxy_ssrf_check and not await url_host_is_public(webhook):
                continue
            await client.post(webhook, json={"owner": owner, "invalid_credentials": items}, timeout=10.0)
        except Exception:  # noqa: BLE001 — an alert hiccup must never break the run
            pass
