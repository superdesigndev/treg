"""A "the catalog doesn't have X" report, filed by anyone: rate-limited per address, attributed to
whoever the credential or same-origin session proves, and answered with the catalog's nearest
matches."""
from __future__ import annotations

from collections.abc import Callable

from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from .. import ratestore
from ..domain.identity.access import optional_credential
from ..models import ToolRequest
from . import catalog_search as search_app

TOOLREQ_HIT_NS = "toolreq"
TOOLREQ_RATE_MAX = 10          # filings per IP per window
TOOLREQ_RATE_WINDOW_S = 3600   # 1 hour
TOOLREQ_SOURCES = {"web", "cli", "mcp", "claude-connector", "api"}


class ToolRequestIn(BaseModel):
    capability: str          # what they wanted — "Ahrefs backlinks", "flight prices", a provider name
    query: str = ""          # the catalog search that came up empty (agents auto-fill this)
    note: str = ""
    contact: str = ""        # optional reach-back; free text, unverified
    source: str = "web"      # web | cli | mcp | claude-connector | api


class Refused(Exception):
    def __init__(self, status_code: int, detail: str) -> None:
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


async def file(db: AsyncSession, body: ToolRequestIn, *, client_ip: str, credential: str, session_cookie: str,
               provider_display: Callable[[str], str]) -> dict:
    """File `body` from `client_ip`, attributed to whoever `credential` (or, without one, the
    same-origin `session_cookie`) proves: attribution, never authorization."""
    await ratestore.sweep(db, TOOLREQ_HIT_NS)
    if not await ratestore.rate_check(db, TOOLREQ_HIT_NS, ratestore.ip_limit(client_ip, TOOLREQ_RATE_MAX),
                                      TOOLREQ_RATE_WINDOW_S):
        await db.commit()  # persist the sweep even on reject
        raise Refused(429, "too many tool requests from here — try again later")
    capability = body.capability.strip()
    if not capability:
        raise Refused(422, "say what tool/capability you need")
    if len(capability) > 200:
        raise Refused(422, "capability is a headline — keep it under 200 chars")
    org_id, user_email = None, ""
    identity = await optional_credential(credential, session_cookie, db)
    if identity is not None and not identity.user.suspended:
        user_email = identity.user.email
        if identity.membership is not None:
            org_id = identity.membership.org_id
    query = body.query.strip()[:300]
    source = body.source if body.source in TOOLREQ_SOURCES else "api"
    row = ToolRequest(
        org_id=org_id,
        user_email=user_email,
        capability=capability,
        query=query,
        note=body.note.strip()[:2000],
        contact=body.contact.strip()[:200],
        source=source,
    )
    db.add(row)
    await db.commit()
    filed = row.id
    await db.close()
    matches = await search_app.request_reply_off_loop(
        capability, query, provider_display,
        cap_key=search_app.request_cap_key(org_id, user_email, client_ip))
    return {"id": filed, "status": "received",
            "note": "logged — requests steer which provider gets keyed next", **matches}
