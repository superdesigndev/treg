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
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from sqlalchemy.exc import IntegrityError

import httpx

from .. import email as email_mod
from ..config import get_settings
from ..domain import provider_resources, team_accounts
from ..infra import agentline_accounts
from ..infra.db import session_maker
from ..models import Org
from ..timeutil import utcnow_naive
from . import provider_resources as provider_resources_app
from . import team_accounts as team_accounts_app
from .billing import owner_email
from .call.types import CallFailure, GatewayFailed

log = logging.getLogger("treg.team_accounts")

TEST = "webhook.test"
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
    if event.get("event_type") == TEST:
        # The provider's own check that the webhook answers: signed like any event, about no account.
        return {"received": True, "test": True}
    return await _apply(provider, event)


async def _apply(provider: str, event: dict, *, late: _Late | None = None) -> dict:
    """Record and apply one event, from a delivery or, `late`, from the sweep's catch-up."""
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
    if late is not None and event_type == RENEWAL_DUE \
            and not await _renewal_still_due(late, provider, org_id, number_id):
        return {"received": True, "emailed": False}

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


# The catch-up of events the provider gave up delivering (`treg-worker team-accounts sweep`): only
# those of the last two days, well inside how long the recorded events are kept, so one is never
# applied twice for having been deleted meanwhile.
CATCH_UP = timedelta(days=2)
_PAGE = 100
_MAX_PAGES = 10
# A renewal notice comes three days before the renewal date; a number renewed since renews thirty
# days later. A date this far past the notice means it was renewed.
_RENEWED_AFTER = timedelta(days=10)


@dataclass(frozen=True)
class _Late:
    client: httpx.AsyncClient
    created_at: datetime


def _time(raw: object) -> datetime | None:
    if not isinstance(raw, str) or not raw:
        return None
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed.astimezone(timezone.utc).replace(tzinfo=None) if parsed.tzinfo else parsed


def _given_up(event: dict) -> bool:
    """The provider stopped delivering it without an answer treg accepted: not delivered, and no
    attempt left."""
    delivery = event.get("delivery")
    return isinstance(delivery, dict) and not delivery.get("delivered_at") \
        and not delivery.get("next_attempt_at")


async def _renewal_still_due(late: _Late, provider: str, org_id: int, number_id: str) -> bool:
    """A late renewal notice goes only to a number not renewed or released since. When its state
    cannot be read, the team is told anyway."""
    reader = provider_resources_app.status_reader(provider, "number")
    if reader is None or not number_id:
        return True
    try:
        key = await team_accounts_app.key_for(org_id, provider, None, may_open=False)
        reading = await reader(late.client, key, number_id)
    except agentline_accounts.AccountApiError as exc:
        return exc.status != 404
    except (CallFailure, GatewayFailed):
        return True
    if reading.ended:
        return False
    return reading.expires_at is None or reading.expires_at <= late.created_at + _RENEWED_AFTER


async def catch_up(provider: str, api, main_key: str, client: httpx.AsyncClient, *,
                   now: datetime | None = None) -> dict:
    """Apply the events of the last `CATCH_UP` the provider gave up delivering that treg has not
    finished: never recorded, or recorded with an email still owed, which the handler sends (a late
    renewal notice only if still due). Pages are read with no session open."""
    now = now or utcnow_naive()
    since = now - CATCH_UP
    found: dict[str, tuple[dict, datetime]] = {}
    for page in range(_MAX_PAGES):
        events = await api.events(client, main_key, limit=_PAGE, offset=page * _PAGE)
        times = [_time(event.get("created_at")) for event in events]
        for event, created in zip(events, times):
            event_id = event.get("event_id")
            if (created is not None and created >= since and _given_up(event)
                    and event.get("event_type") != TEST and isinstance(event_id, str) and event_id):
                found[event_id] = (event, created)
        if len(events) < _PAGE or any(created is not None and created < since for created in times):
            break
    async with session_maker() as db:
        done = await team_accounts.done_event_ids(db, provider, list(found), _EMAILED)
    out = {"applied": 0, "failed": 0}
    for event_id, (event, created) in found.items():
        if event_id in done:
            continue
        try:
            await _apply(provider, event, late=_Late(client, created))
            out["applied"] += 1
        except Exception as exc:  # noqa: BLE001 - one event failing never stops the others; the next run retries it
            log.warning("%s event %s could not be caught up: %s", provider, event_id,
                        exc if isinstance(exc, EventRefused) else type(exc).__name__)
            out["failed"] += 1
    return out
