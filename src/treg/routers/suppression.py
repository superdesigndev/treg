"""Staff routes for the people opt-out list (docs/context/architecture/suppression.md).

Behind `require_superadmin` under /admin/, like the other staff routes; the private admin calls
them with the env admin token and names its signed-in operator in `actor`. A value sent here is
never echoed back or logged: answers carry the entry's reference, kind, note and dates only,
and on an add its `warnings` (and for a phone, `advice`): codes only, never the value.
"""
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict

from ..application import suppression
from ..domain.identity.access import require_superadmin, staff_actor

router = APIRouter()

_STATUS = {"invalid": 422, "not_found": 404, "conflict": 409, "unconfigured": 503,
           "key_mismatch": 503, "key_check_missing": 503}


class Identifier(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: str
    value: str


class AddIn(Identifier):
    note: str = ""
    request_received_at: datetime | None = None
    actor: str | None = None


class RequestIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    values: list[Identifier]
    note: str = ""
    request_received_at: datetime | None = None
    actor: str | None = None


def _utc(received: datetime | None) -> datetime | None:
    if received is not None and received.tzinfo is not None:
        return received.astimezone(timezone.utc).replace(tzinfo=None)
    return received


def _private(body) -> JSONResponse:
    return JSONResponse(body, headers={"Cache-Control": "private, no-store"})


async def _run(awaitable):
    try:
        return _private(await awaitable)
    except suppression.SuppressionError as exc:
        raise HTTPException(_STATUS.get(exc.kind, 400), str(exc)) from None


@router.post("/admin/suppression", include_in_schema=False)
async def suppression_add(body: AddIn, principal: str = Depends(require_superadmin)):
    return await _run(suppression.add(body.kind, body.value, note=body.note,
                                      added_by=staff_actor(body.actor),
                                      request_received_at=_utc(body.request_received_at)))


@router.post("/admin/suppression/request", include_in_schema=False)
async def suppression_add_request(body: RequestIn, principal: str = Depends(require_superadmin)):
    return await _run(suppression.add_request([(v.kind, v.value) for v in body.values], note=body.note,
                                              added_by=staff_actor(body.actor),
                                              request_received_at=_utc(body.request_received_at)))


@router.post("/admin/suppression/check", include_in_schema=False)
async def suppression_check(body: Identifier, principal: str = Depends(require_superadmin)):
    return await _run(suppression.check(body.kind, body.value))


@router.get("/admin/suppression", include_in_schema=False)
async def suppression_list(limit: int = 200, before_id: int | None = None,
                     principal: str = Depends(require_superadmin)):
    return await _run(suppression.entries(min(max(limit, 1), 500), before_id))


@router.delete("/admin/suppression/request/{request_id}", include_in_schema=False)
async def suppression_remove_request(request_id: str, principal: str = Depends(require_superadmin)):
    return await _run(suppression.remove_request(request_id))


@router.delete("/admin/suppression/{entry_id}", include_in_schema=False)
async def suppression_remove(entry_id: int, principal: str = Depends(require_superadmin)):
    return await _run(suppression.remove(entry_id))
