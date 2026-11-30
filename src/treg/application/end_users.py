"""A team's end users and their connections: list, read, remove."""

from __future__ import annotations

from sqlalchemy import delete
from sqlmodel import select

from .. import health, oauth
from ..domain.connections import end_users as end_user_rules
from ..infra.db import session_maker
from ..models import EndUser, PendingOAuth, Secret

MAX_PAGE = 100


class EndUserError(Exception):
    def __init__(self, kind: str, detail: str):
        self.kind = kind
        self.detail = detail
        super().__init__(kind)


def _connection_view(s: Secret) -> dict:
    refreshable = oauth.secret_is_refreshable(s)
    return {
        "provider": s.provider,
        "authorization_method": s.authorization_method,
        "account": s.resource_name or s.resource_ref or None,
        "status": s.health_status,
        "expiry_state": oauth.expiry_state(s.expires_at, refreshable),
        "expires_at": s.expires_at.isoformat() if s.expires_at else None,
        "needs_reconnect": health.needs_reconnect(s),
        "connected_at": s.created_at.isoformat(),
    }


def _valid(external_id: str) -> str:
    try:
        return end_user_rules.valid_external_id(external_id)
    except end_user_rules.EndUserRuleError as exc:
        raise EndUserError("invalid_end_user", str(exc)) from None


async def _find(db, org_id: int, external_id: str) -> EndUser:
    found = (await db.execute(select(EndUser).where(
        EndUser.org_id == org_id, EndUser.external_id == _valid(external_id)))).scalars().first()
    if found is None:
        raise EndUserError("unknown_end_user", f"no end user {external_id!r} in this team")
    return found


async def list_end_users(*, org_id: int, after: int = 0, limit: int = 50) -> dict:
    """One page of the team's end users, oldest first, each with its connected providers."""
    limit = max(1, min(limit, MAX_PAGE))
    async with session_maker() as db:
        rows = (await db.execute(
            select(EndUser).where(EndUser.org_id == org_id, EndUser.id > after)
            .order_by(EndUser.id).limit(limit + 1)
        )).scalars().all()
        page = rows[:limit]
        providers: dict[int, list[str]] = {}
        if page:
            pairs = (await db.execute(
                select(Secret.end_user_id, Secret.provider).where(
                    Secret.org_id == org_id,
                    Secret.end_user_id.in_([e.id for e in page]))  # type: ignore[union-attr]
                .group_by(Secret.end_user_id, Secret.provider)
            )).all()
            for end_user_id, provider in pairs:
                providers.setdefault(end_user_id, []).append(provider)
        return {
            "end_users": [{
                "end_user": e.external_id,
                "created_at": e.created_at.isoformat(),
                "providers": sorted(providers.get(e.id, [])),
            } for e in page],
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
            "created_at": end_user.created_at.isoformat(),
            "connections": [_connection_view(s) for s in secrets],
        }


async def remove_end_user_connection(*, org_id: int, external_id: str, provider: str) -> dict:
    """Forget the end user's connection(s) to one provider. Every grant method goes."""
    async with session_maker() as db:
        end_user = await _find(db, org_id, external_id)
        removed = (await db.execute(delete(Secret).where(
            Secret.org_id == org_id, Secret.end_user_id == end_user.id, Secret.provider == provider,
        ))).rowcount
        if not removed:
            raise EndUserError("unknown_connection", f"{external_id!r} has no {provider} connection")
        await db.commit()
        return {"end_user": external_id, "provider": provider, "removed": removed}


async def remove_end_user(*, org_id: int, external_id: str) -> dict:
    """Forget the end user: every connection, every unfinished connect link, and the end user."""
    async with session_maker() as db:
        end_user = await _find(db, org_id, external_id)
        removed = (await db.execute(delete(Secret).where(
            Secret.org_id == org_id, Secret.end_user_id == end_user.id))).rowcount
        await db.execute(delete(PendingOAuth).where(
            PendingOAuth.org_id == org_id, PendingOAuth.end_user_id == end_user.id))
        await db.delete(end_user)
        await db.commit()
        return {"end_user": external_id, "removed_connections": removed}

