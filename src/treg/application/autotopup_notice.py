"""The owner email for a team whose own auto top-up settings refuse its calls.

`treg-worker billing autotopup-blocked` hands over the teams it posts (`Blocked.posted`: held
against their wish). Each owner hears which setting holds the refill, with the team's numbers, at
most once every `SPACING_S` and at most `MAX_UNANSWERED` times while the team changes none of its
own choices (`Blocked.choices`); a change starts the count again. Off while
`autotopup_blocked_email_from` is empty. The mark lives in the key-value store (`ratestore`), keyed by
team; it is written only after Resend accepted the email, so a failed send costs nothing.
"""

from __future__ import annotations

import time

from .. import email as email_mod
from .. import ratestore
from ..config import get_settings
from ..infra.db import session_maker
from .autotopup_watch import Blocked

KV_NS = "autotopup_blocked_email"
SPACING_S = 48 * 3600
MAX_UNANSWERED = 5
_KEEP_S = 365 * 86400


def _api_key(sender: str) -> str:
    """The Resend key for `sender`: its own key, or the shared one for a From on treg.to itself."""
    s = get_settings()
    if s.autotopup_blocked_resend_api_key:
        return s.autotopup_blocked_resend_api_key
    domain = sender.rsplit("@", 1)[-1].strip(" >").lower()
    return s.resend_api_key if domain == "treg.to" else ""


async def email_owners(blocked: list[Blocked], *, now: float | None = None) -> dict:
    """Email each posted team's owner when its spacing and count allow; returns what happened."""
    s = get_settings()
    sender = s.autotopup_blocked_email_from
    out = {"sent": 0, "failed": 0, "skipped": 0}
    if not sender:
        return out
    key = _api_key(sender)
    now = time.time() if now is None else now
    for b in blocked:
        if not (b.posted and b.owner_email and email_mod.autotopup_blocked_covers(b.limit)):
            out["skipped"] += 1
            continue
        async with session_maker() as db:
            mark = await ratestore.kv_get(db, KV_NS, str(b.org_id)) or {}
            await db.commit()
        sent = int(mark.get("sent", 0)) if mark.get("choices") == b.choices else 0
        if now - float(mark.get("last_at", 0)) < SPACING_S or sent >= MAX_UNANSWERED or not key:
            out["skipped"] += 1
            continue
        if not await email_mod.send_autotopup_blocked(b.owner_email, b.name, b.limit, b.detail, sender=sender,
                                                      reply_to=s.autotopup_blocked_email_reply_to, api_key=key,
                                                      disabled_reason=b.disabled_reason):
            out["failed"] += 1
            continue
        async with session_maker() as db:
            await ratestore.kv_put(db, KV_NS, str(b.org_id),
                                   {"sent": sent + 1, "last_at": now, "choices": b.choices}, ttl_s=_KEEP_S)
            await db.commit()
        out["sent"] += 1
    return out
