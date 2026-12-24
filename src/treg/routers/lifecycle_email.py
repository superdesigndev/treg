"""The unsubscribe link of lifecycle email. GET shows a button and changes nothing, because mail
scanners open links; POST turns lifecycle email off, and is also what a mail client's one-click
unsubscribe sends (RFC 8058)."""

from __future__ import annotations

from urllib.parse import urlencode

from fastapi import APIRouter
from fastapi.responses import HTMLResponse

from ..application import lifecycle_email
from .auth import _AUTH_HEAD, _BRAND, _auth_page

app = APIRouter()

_INVALID = ("This link is not valid", "Use the unsubscribe link in the email you received.")


@app.get("/email/unsubscribe", include_in_schema=False)
async def unsubscribe_page(u: int = 0, t: str = "") -> HTMLResponse:
    if not lifecycle_email.valid_unsubscribe(u, t):
        return _auth_page(*_INVALID, ok=False, status=400)
    action = "/email/unsubscribe?" + urlencode({"u": u, "t": t})
    return HTMLResponse(
        f'{_AUTH_HEAD}<body><div class="wrap"><div class="card">{_BRAND}'
        "<h1>Unsubscribe from treg updates?</h1>"
        "<p>You will stop getting emails about your team's credit and usage. Sign-in codes, "
        "invitations and receipts still arrive.</p>"
        f'<form method="post" action="{action}" style="margin-top:24px"><button class="pbtn" type="submit">Unsubscribe</button></form>'
        "</div></div></body></html>",
        headers={"Cache-Control": "no-store"})


@app.post("/email/unsubscribe", include_in_schema=False)
async def unsubscribe(u: int = 0, t: str = "") -> HTMLResponse:
    if not await lifecycle_email.turn_off(u, t):
        return _auth_page(*_INVALID, ok=False, status=400)
    return _auth_page("You are unsubscribed", "treg will not send you these emails again.")
