"""Provider → treg: events about the teams' accounts on treg's key (team-accounts.md)."""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request

from ..application import team_account_events

router = APIRouter()


@router.post("/team-accounts/agentline/events", include_in_schema=False)
async def agentline_team_account_events(request: Request) -> dict:
    """404 when unconfigured, so a deploy without the secret exposes no unauthenticated POST surface."""
    try:
        return await team_account_events.receive(
            "agentline", await request.body(), request.headers.get("x-webhook-signature", ""))
    except team_account_events.EventRefused as exc:
        raise HTTPException(exc.status, str(exc)) from exc
