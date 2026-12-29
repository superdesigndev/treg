"""A team's end users and their connections: list, read, remove."""

from __future__ import annotations

from datetime import timedelta

from sqlalchemy import and_, delete, exists, func, or_, update
from sqlmodel import select

from .. import health, oauth, oauth_providers
from ..domain.connections.refresh import EXPIRING_SOON_DAYS
from ..domain.connections import end_users as end_user_rules
from ..infra.db import session_maker
from ..models import CallRecord, EndUser, EndUserJob, PendingOAuth, Secret
from ..timeutil import utcnow_naive

MAX_PAGE = 100
# How far back one end user's call list reads: `callrecord.end_user_id` has no index.
CALL_LIST_DAYS = 7


class EndUserError(Exception):
    def __init__(self, kind: str, detail: str):
        self.kind = kind
        self.detail = detail
        super().__init__(kind)


def _renewal_failed(s: Secret) -> bool:
    """treg's last renewal of this token failed (`refresh.ensure_fresh` keeps the reason until a
    renewal succeeds): the end user revoked access or the grant is gone. The health run skips
    end-user connections, so this is the only place it shows."""
    return s.kind == "oauth" and bool(s.last_error)


def _capabilities(s: Secret) -> list[str]:
    """The permission levels the end user granted, such as `read` and `post`."""
    provider = oauth_providers.get(s.provider) if s.provider else None
    return provider.satisfied_capabilities((s.granted_scopes or "").split()) if provider else []


def _connection_view(s: Secret) -> dict:
    refreshable = oauth.secret_is_refreshable(s)
    return {
        "provider": s.provider,
        "authorization_method": s.authorization_method,
        "account": s.resource_name or s.resource_ref or None,
        "account_id": s.resource_ref or None,
        "capabilities": _capabilities(s),
        "status": s.health_status,
        "expiry_state": oauth.expiry_state(s.expires_at, refreshable),
        "expires_at": s.expires_at.isoformat() if s.expires_at else None,
        "needs_reconnect": _renewal_failed(s) or health.needs_reconnect(s),
        "added_by": s.owner or None,
        "connected_at": s.created_at.isoformat(),
    }


def _valid(external_id: str) -> str:
    try:
        return end_user_rules.valid_external_id(external_id)
    except end_user_rules.EndUserRuleError as exc:
        raise EndUserError("invalid_end_user", str(exc)) from None


def _internal_id(org_id: int, external_id: str):
    return select(EndUser.id).where(EndUser.org_id == org_id, EndUser.external_id == external_id.strip())


async def internal_id(db, org_id: int, external_id: str) -> int | None:
    """The id this end user's calls carry (`CallRecord.end_user_id`), None when the team has no such
    end user: `call_predicates` for calls that are not in this database."""
    return (await db.execute(_internal_id(org_id, external_id))).scalar_one_or_none()


def call_predicates(org_id: int, external_id: str | None) -> list:
    """Keeps only the calls made as this end user; none when the team has no such end user. A request
    that names no end user (None) keeps every call."""
    if external_id is None:
        return []
    return [CallRecord.end_user_id == _internal_id(org_id, external_id).scalar_subquery()]


async def _find(db, org_id: int, external_id: str) -> EndUser:
    found = (await db.execute(select(EndUser).where(
        EndUser.org_id == org_id, EndUser.external_id == _valid(external_id)))).scalars().first()
    if found is None:
        raise EndUserError("unknown_end_user", f"no end user {external_id!r} in this team")
    return found


ATTENTION_STATUSES = ("invalid", "setup_required")


def _needs_attention(secrets: list[Secret]) -> bool:
    return any(s.health_status in ATTENTION_STATUSES or _renewal_failed(s) or health.needs_reconnect(s)
               for s in secrets)


def _attention_clause():
    """SQL twin of `_needs_attention` for one end user's connections: broken, a renewal that
    failed, or a token treg cannot renew that is expiring or gone (refresh.expiry_state)."""
    soon = utcnow_naive() + timedelta(days=EXPIRING_SOON_DAYS)
    return or_(
        Secret.health_status.in_(ATTENTION_STATUSES),  # type: ignore[attr-defined]
        and_(Secret.kind == "oauth", Secret.last_error != ""),
        and_(Secret.kind == "oauth", Secret.refreshable.is_not(True),  # type: ignore[union-attr]
             Secret.expires_at.is_not(None), Secret.expires_at <= soon),  # type: ignore[union-attr,operator]
    )


def _like(text: str) -> str:
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


async def list_end_users(*, org_id: int, after: int = 0, limit: int = 50, q: str = "",
                         provider: str = "", attention: bool = False) -> dict:
    """One page of the team's end users, oldest first, with the total that match the filters.

    `q` matches the start of the team's id or any part of the label, ignoring case; `provider`
    keeps end users with a connection to it; `attention` keeps those with a connection that is
    broken or about to stop working."""
    limit = max(1, min(limit, MAX_PAGE))
    q = q.strip()[:128]
    filters = [EndUser.org_id == org_id]
    if q:
        pattern = _like(q.lower())
        filters.append(or_(func.lower(EndUser.external_id).like(pattern + "%", escape="\\"),
                           func.lower(EndUser.label).like("%" + pattern + "%", escape="\\")))
    if provider:
        filters.append(exists().where(Secret.org_id == org_id, Secret.end_user_id == EndUser.id,
                                      Secret.provider == provider))
    if attention:
        filters.append(exists().where(Secret.org_id == org_id, Secret.end_user_id == EndUser.id,
                                      _attention_clause()))
    async with session_maker() as db:
        total = (await db.execute(select(func.count()).select_from(EndUser).where(*filters))).scalar_one()
        rows = (await db.execute(
            select(EndUser).where(*filters, EndUser.id > after).order_by(EndUser.id).limit(limit + 1)
        )).scalars().all()
        page = rows[:limit]
        by_user: dict[int, list[Secret]] = {}
        if page:
            secrets = (await db.execute(select(Secret).where(
                Secret.org_id == org_id,
                Secret.end_user_id.in_([e.id for e in page]),  # type: ignore[union-attr]
            ))).scalars().all()
            for secret in secrets:
                by_user.setdefault(secret.end_user_id, []).append(secret)
        return {
            "end_users": [{
                "end_user": e.external_id,
                "label": e.label,
                "created_by": e.created_by or None,
                "created_at": e.created_at.isoformat(),
                "providers": sorted({s.provider for s in by_user.get(e.id, [])}),
                "limits": _limits(e),
                "needs_attention": _needs_attention(by_user.get(e.id, [])),
            } for e in page],
            "total": total,
            "next": str(page[-1].id) if len(rows) > limit else None,
        }


async def get_end_user(*, org_id: int, external_id: str) -> dict:
    async with session_maker() as db:
        end_user = await _find(db, org_id, external_id)
        secrets = (await db.execute(select(Secret).where(
            Secret.org_id == org_id, Secret.end_user_id == end_user.id
        ).order_by(Secret.provider, Secret.id))).scalars().all()
        return {
            "end_user": end_user.external_id,
            "label": end_user.label,
            "created_by": end_user.created_by or None,
            "created_at": end_user.created_at.isoformat(),
            "limits": _limits(end_user),
            "connections": [_connection_view(s) for s in secrets],
        }


def _limits(end_user: EndUser) -> dict:
    """The end user's own limits per UTC day: None follows the team's, -1 is no limit."""
    return {"daily_cap_micro": end_user.daily_cap_micro, "calls_per_day": end_user.calls_per_day}


async def set_end_user_limits(*, org_id: int, external_id: str, limits: dict) -> dict:
    async with session_maker() as db:
        end_user = await _find(db, org_id, external_id)
        for name, value in limits.items():
            setattr(end_user, name, value)
        await db.commit()
        return {"end_user": end_user.external_id, "limits": _limits(end_user)}


async def remove_end_user_connection(*, org_id: int, external_id: str, provider: str) -> dict:
    """Forget the end user's connection(s) to one provider, and cancel its unused connect links.
    Every grant method goes. Links first: the update waits for a callback that is saving, so the
    delete sees the connection it saved."""
    async with session_maker() as db:
        end_user = await _find(db, org_id, external_id)
        cancelled = (await db.execute(update(PendingOAuth).where(
            PendingOAuth.org_id == org_id, PendingOAuth.end_user_id == end_user.id,
            PendingOAuth.provider == provider, PendingOAuth.status == "pending",
        ).values(status="error", detail="the team disconnected this provider"))).rowcount
        removed = (await db.execute(delete(Secret).where(
            Secret.org_id == org_id, Secret.end_user_id == end_user.id, Secret.provider == provider,
        ))).rowcount
        if not removed and not cancelled:
            raise EndUserError("unknown_connection", f"{external_id!r} has no {provider} connection")
        await db.commit()
        return {"end_user": external_id, "provider": provider, "removed": removed}


async def remove_end_user(*, org_id: int, external_id: str) -> dict:
    """Forget the end user: every connection, every unfinished connect link, and the end user."""
    async with session_maker() as db:
        end_user = await _find(db, org_id, external_id)
        await db.execute(delete(PendingOAuth).where(
            PendingOAuth.org_id == org_id, PendingOAuth.end_user_id == end_user.id))
        removed = (await db.execute(delete(Secret).where(
            Secret.org_id == org_id, Secret.end_user_id == end_user.id))).rowcount
        await db.execute(delete(EndUserJob).where(EndUserJob.end_user_id == end_user.id))
        await db.delete(end_user)
        await db.commit()
        return {"end_user": external_id, "removed_connections": removed}

