"""Events a provider posts about team accounts (docs/context/architecture/team-accounts.md).

The provider signs each delivery with an HMAC of the raw body under the secret it gave treg when
the webhook was set. An event is recorded once by its id: a released number leaves the team's
resources, and a renewal that is due or inbound credit that is used up is emailed to the team's
owner. The email goes after the commit, with no session open; when it cannot be sent the record
is dropped and the delivery refused, so the provider's retry tries again.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging

from sqlalchemy.exc import IntegrityError

from .. import email as email_mod
from ..config import get_settings
from ..domain import provider_resources, team_accounts
from ..infra.db import session_maker
from ..models import Org
from .billing import owner_email

log = logging.getLogger("treg.team_accounts")

RELEASED = "number.released"
RENEWAL_DUE = "number.renewal_due"
INBOUND_USED_UP = "number.inbound_cap_exhausted"
_EMAILED = (RENEWAL_DUE, INBOUND_USED_UP)
_MAX_FIELD = 200


class EventRefused(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


def _secret(provider: str) -> str:
    return {"agentline": get_settings().agentline_events_secret}.get(provider, "")


def configured(provider: str) -> bool:
    return bool(_secret(provider))


def _signed(secret: str, body: bytes, signature: str) -> bool:
    expected = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest().encode()
    return hmac.compare_digest(expected, signature.strip().lower().encode("latin-1", "replace"))


def _field(event: dict, name: str, *, required: bool = False) -> str:
    value = event.get(name)
    if value is None and not required:
        return ""
    if not isinstance(value, str) or not value or len(value) > _MAX_FIELD:
        raise EventRefused(400, f"the event has no valid {name}")
    return value


def _text(event: dict, name: str) -> str:
    value = event.get(name)
    return value if isinstance(value, str) and len(value) <= _MAX_FIELD else ""


def _money(value) -> str:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return ""
    return f"${value:,.2f}"


async def receive(provider: str, body: bytes, signature: str) -> dict:
    """Verify, record and apply one delivery. Raises `EventRefused` with the HTTP status to answer."""
    secret = _secret(provider)
    if not secret:
        raise EventRefused(404, "not found")
    if not _signed(secret, body, signature):
        raise EventRefused(401, "invalid signature")
    try:
        event = json.loads(body)
    except ValueError:
        raise EventRefused(400, "the body is not JSON") from None
    if not isinstance(event, dict):
        raise EventRefused(400, "the body is not an event")
    event_id = _field(event, "event_id", required=True)
    event_type = _field(event, "event_type", required=True)
    account_ref = _field(event, "sub_account_id", required=True)
    number_id = _field(event, "number_id")
    phone_number, inbound_used = _text(event, "phone_number"), _money(event.get("inbound_used_usd"))

    to, team = "", ""
    async with session_maker() as db:
        account = await team_accounts.by_account_ref(db, provider, account_ref)
        org_id = account.org_id if account is not None else None
        try:
            row = await team_accounts.record_event(
                db, provider=provider, event_id=event_id, event_type=event_type, org_id=org_id,
                account_ref=account_ref, number_id=number_id)
        except IntegrityError:
            await db.rollback()
            return {"received": True, "duplicate": True}
        event_row_id = row.id
        if org_id is not None and event_type == RELEASED and number_id:
            resource = await provider_resources.owned(db, org_id, provider, "number", number_id)
            if resource is not None:
                provider_resources.tombstone(resource)
        if org_id is not None and event_type in _EMAILED:
            org = await db.get(Org, org_id)
            if org is not None:
                to, team = await owner_email(db, org_id), org.name or org.slug
        await db.commit()
    if org_id is None:
        log.warning("%s event %s names no team account", provider, event_type)
    if not to:
        return {"received": True}

    sent = await email_mod.send_team_number_notice(
        to, team, event_type, phone_number=phone_number, inbound_used=inbound_used)
    async with session_maker() as db:
        if sent:
            await team_accounts.event_emailed(db, event_row_id)
        elif get_settings().resend_api_key:
            await team_accounts.forget_event(db, event_row_id)
        await db.commit()
    if not sent and get_settings().resend_api_key:
        raise EventRefused(503, "the team could not be told yet; deliver it again")
    return {"received": True}
