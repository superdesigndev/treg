"""The call gateway's side of treg, and the staff routes that move a team to it (gateway.md)."""

from __future__ import annotations

import hmac
from typing import Literal

from fastapi import APIRouter, Depends, Header, HTTPException, Response
from fastapi.responses import JSONResponse

from ..application import gateway_export, gateway_teams
from ..config import get_settings
from ..domain.gateway import MoveError
from ..domain.identity.access import require_superadmin

router = APIRouter()
_PRIVATE = {"Cache-Control": "private, no-store"}


async def require_gateway(authorization: str = Header(default="")) -> None:
    """404 without a token in the settings, so that a server without a gateway shows no such route."""
    token = get_settings().gateway_token
    if not token:
        raise HTTPException(404, "Not Found")
    if not hmac.compare_digest(authorization.encode(), f"Bearer {token}".encode()):
        raise HTTPException(401, "invalid token")


@router.get("/gateway", include_in_schema=False, dependencies=[Depends(require_gateway)])
async def gateway_snapshot(have: int = 0) -> Response:
    try:
        content = await gateway_export.current(have)
    except gateway_export.ExportError as exc:
        raise HTTPException(503, str(exc)) from None
    return Response(status_code=204) if content is None else JSONResponse(content, headers=_PRIVATE)


@router.get("/gateway/companies/{sha}", include_in_schema=False, dependencies=[Depends(require_gateway)])
async def gateway_companies(sha: str) -> Response:
    body = await gateway_export.companies(sha)
    if body is None:
        raise HTTPException(404, "this is not the current table")
    return Response(body, media_type="application/octet-stream", headers=_PRIVATE)


@router.get("/admin/gateway/teams", include_in_schema=False)
async def gateway_teams_list(_: str = Depends(require_superadmin)) -> list[dict]:
    return await gateway_teams.listing()


@router.post("/admin/gateway/teams/{org_id}/{step}", include_in_schema=False)
async def gateway_move_team(org_id: int, step: Literal["begin", "finish", "cancel"], _: str = Depends(require_superadmin)) -> dict:
    try:
        return await gateway_teams.take_step(org_id, step)
    except MoveError as exc:
        raise HTTPException(409, str(exc)) from None
