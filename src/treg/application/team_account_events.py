"""Events a provider posts about team accounts (docs/context/architecture/team-accounts.md).

The provider signs each delivery with an HMAC of the raw body under the secret it gave treg when
the webhook was set. An event is recorded once by its id: a released number leaves the team's
resources, and a renewal that is due or inbound credit that is used up is emailed to the team's
owner. The email goes after the commit, with no session open, under a claim on the event: when it
is not sent, the delivery is refused and the provider's next delivery of the event sends it, as
does any later delivery of an event whose email never went out.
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

    async with session_maker() as db:
        account = await team_accounts.by_account_ref(db, provider, account_ref)
        org_id = account.org_id if account is not None else None
        try:
            row = await team_accounts.record_event(
                db, provider=provider, event_id=event_id, event_type=event_type, org_id=org_id,
                account_ref=account_ref, number_id=number_id)
        except IntegrityError:
            await db.rollback()
            row = await team_accounts.event(db, provider, event_id)
            if row is None or row.emailed_at is not None or row.org_id is None \
                    or row.event_type not in _EMAILED:
                return {"received": True, "duplicate": True}
            # Recorded before, but its email never went out: this delivery sends it.
            event_row_id, org_id, event_type = row.id, row.org_id, row.event_type
            to, team = await _owner(db, org_id)
            await db.commit()
        else:
            event_row_id = row.id
            if org_id is not None and event_type == RELEASED and number_id:
                resource = await provider_resources.owned(db, org_id, provider, "number", number_id)
                if resource is not None:
                    provider_resources.tombstone(resource)
            to, team = ("", "")
            if org_id is not None and event_type in _EMAILED:
                to, team = await _owner(db, org_id)
            await db.commit()
    if org_id is None:
        log.warning("%s event %s names no team account", provider, event_type)
    if not to:
        return {"received": True}

    async with session_maker() as db:
        claimed = await team_accounts.claim_email(db, event_row_id)
        await db.commit()
    if not claimed:
        # Another delivery is sending it, or one died mid-send and its claim has not run out:
        # the provider delivers again later, by when it is either sent or free to send.
        raise EventRefused(503, "the team is being told; deliver it again later")
    sent = await email_mod.send_team_number_notice(
        to, team, event_type, phone_number=phone_number, inbound_used=inbound_used,
        idempotency_key=f"team-account-event/{provider}/{event_id}")
    async with session_maker() as db:
        if sent:
            await team_accounts.event_emailed(db, event_row_id)
        else:
            await team_accounts.release_email(db, event_row_id)
        await db.commit()
    if not sent and get_settings().resend_api_key:
        raise EventRefused(503, "the team could not be told yet; deliver it again")
    return {"received": True}


async def _owner(db, org_id: int) -> tuple[str, str]:
    org = await db.get(Org, org_id)
    if org is None:
        return "", ""
    return await owner_email(db, org_id), org.name or org.slug
