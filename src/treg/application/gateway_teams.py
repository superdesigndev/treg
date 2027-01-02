"""Staff move a team to the call gateway and see where a move stands (docs/context/architecture/gateway.md)."""

from __future__ import annotations

from ..domain import gateway
from ..infra.db import admin_session_maker
from ..models import GatewayTeam

STEPS = {"begin": gateway.begin, "finish": gateway.finish, "cancel": gateway.cancel}


async def take_step(org_id: int, step: str) -> dict:
    async with admin_session_maker() as db:
        row = await STEPS[step](db, org_id)
        await db.commit()
        return _view(row) if row is not None else {"org_id": org_id, "state": "on_treg"}


async def listing() -> list[dict]:
    async with admin_session_maker() as db:
        return [_view(row) for row in await gateway.teams(db)]


def _view(row: GatewayTeam) -> dict:
    return {"org_id": row.org_id, "account": row.account, "state": "moved" if row.moved_at else "moving",
            "started_at": row.started_at.isoformat(), "moved_at": row.moved_at and row.moved_at.isoformat(),
            "opening_micro": row.opening_micro if row.moved_at else None}
