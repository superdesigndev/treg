"""Feedback intake and private reads; all writes use the application transaction."""

from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.ext.asyncio import AsyncSession

from ..application import feedback as feedback_app
from ..application.call.resolve import END_USER_HEADER
from ..caller_metadata import _client_of
from ..domain import feedback
from ..domain.feedback import marks, reviews
from ..domain.governance.access import pinned_tag_predicates
from ..models import Feedback
from ..domain.identity.access import Caller, require_member, require_superadmin
from ..feedback_contract import FeedbackCategory
from ..infra.db import get_admin_session, get_session
from . import view
from .responses import feedback as F
from .views import account as account_views

app = APIRouter()


@app.post("/feedback", status_code=201, response_model=F.FeedbackReceived)
async def submit_feedback(body: feedback_app.FeedbackIn, caller: Caller = Depends(require_member)) -> dict:
    try:
        return await feedback_app.feedback_from(caller, body)
    except feedback_app.Refused as exc:
        raise HTTPException(exc.status_code, exc.detail) from None


@app.get("/feedback/{feedback_id}", response_model=F.FeedbackView)
async def get_feedback(
    feedback_id: int, caller: Caller = Depends(require_member),
    db: AsyncSession = Depends(get_session),
) -> dict:
    row = await feedback.get(db, feedback_id, caller.org_id,
                             *pinned_tag_predicates(Feedback.tags, caller.membership.pinned_tags))
    if row is None:
        raise HTTPException(404, "Feedback not found")
    return {"feedback_id": row.id, "status": "received", "category": row.category,
            "message": row.message, "call_ids": row.call_ids, "endpoint_id": row.endpoint_id,
            "created_at": row.created_at}


@view.renders(get_feedback)
async def _feedback_view(answer: view.Answer) -> str:
    return account_views.feedback(answer.status, answer.json())


@app.get("/admin/feedback", include_in_schema=False)
async def admin_feedback(
    limit: int = Query(50, ge=1, le=100), before: int | None = Query(None, ge=1),
    category: FeedbackCategory | None = None,
    _admin: str = Depends(require_superadmin), db: AsyncSession = Depends(get_admin_session),
) -> dict:
    rows = await feedback.recent(db, limit=limit, before=before, category=category)
    return {"items": [row.model_dump() for row in rows],
            "next_before": rows[-1].id if len(rows) == limit else None}


@app.post("/reviews", status_code=201, response_model=F.ReviewReceived, response_model_exclude_unset=True)
async def submit_review(
    body: feedback_app.ReviewIn, request: Request, response: Response,
    caller: Caller = Depends(require_member),
) -> dict:
    try:
        out, inserted = await feedback_app.review_from(
            caller, body, client=_client_of(request), end_user=request.headers.get(END_USER_HEADER))
    except feedback_app.Refused as exc:
        raise HTTPException(exc.status_code, exc.detail) from None
    response.status_code = 201 if inserted else 200
    return out


@app.get("/admin/reviews", include_in_schema=False)
async def admin_reviews(
    limit: int = Query(50, ge=1, le=100), before: int | None = Query(None, ge=1),
    endpoint_id: str | None = None,
    _admin: str = Depends(require_superadmin), db: AsyncSession = Depends(get_admin_session),
) -> dict:
    rows = await reviews.recent(db, limit=limit, before=before, endpoint_id=endpoint_id)
    return {"items": [row.model_dump() for row in rows],
            "next_before": rows[-1].id if len(rows) == limit else None}


@app.post("/marks", status_code=201, response_model=F.MarkReceived)
async def submit_mark(
    body: feedback_app.MarkIn, request: Request, response: Response,
    caller: Caller = Depends(require_member),
) -> dict:
    try:
        out, inserted = await feedback_app.mark_from(
            caller, body, client=_client_of(request), end_user=request.headers.get(END_USER_HEADER))
    except feedback_app.Refused as exc:
        raise HTTPException(exc.status_code, exc.detail) from None
    response.status_code = 201 if inserted else 200
    return out


@app.get("/admin/marks", include_in_schema=False)
async def admin_marks(
    limit: int = Query(50, ge=1, le=100), before: int | None = Query(None, ge=1),
    endpoint_id: str | None = None,
    _admin: str = Depends(require_superadmin), db: AsyncSession = Depends(get_admin_session),
) -> dict:
    rows = await marks.recent(db, limit=limit, before=before, endpoint_id=endpoint_id)
    return {"items": [row.model_dump() for row in rows],
            "next_before": rows[-1].id if len(rows) == limit else None}


@app.get("/comparisons/next", status_code=204)
async def next_comparison(_caller: Caller = Depends(require_member), compact: bool = False) -> Response:
    """Compatibility endpoint for older clients. Always returns an empty 204 response."""
    return Response(status_code=204)


class ComparisonIn(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    comparison_id: int = Field(ge=1)
    choice: Literal["1", "2", "tie", "both_bad"]
    reason: str | None = Field(default=None, min_length=1, max_length=300)


@app.post("/comparisons", status_code=404, responses={404: {"description": "Comparison not found in this team."}})
async def submit_comparison(body: ComparisonIn, _caller: Caller = Depends(require_member)) -> dict:
    raise HTTPException(404, "Comparison not found in this team.")
