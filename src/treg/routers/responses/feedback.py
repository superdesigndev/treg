"""Feedback, reviews and marks an agent leaves about catalog calls."""

from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel


class FeedbackReceived(BaseModel):
    feedback_id: int
    status: str


class FeedbackView(BaseModel):
    feedback_id: int
    status: str
    category: str
    message: str
    call_ids: list[str]
    endpoint_id: str | None
    created_at: datetime


class ReviewReceived(BaseModel):
    """`status` is `received` (201) or `already_reviewed` (200); `mark_id` when rows were marked."""

    review_id: int
    status: str
    mark_id: int | None = None


class MarkReceived(BaseModel):
    """`status` is `received` (201) or `already_received` (200)."""

    mark_id: int
    status: str
