"""How often an agent is told to offer its user a review, and the user's own switch.

Counted per person, across teams: the user is the one who gets asked. The gap to the next offer
grows with every offer nobody answered with a review (`review_offer_gap_days`), and past the last
gap the person is left alone for a year. A review sets the count back to one, so the second gap applies.
"""
from __future__ import annotations

import time

from ..config import get_settings
from ..domain.identity.emails import is_machine_email
from ..infra import kv
from ..infra.db import session_maker
from ..models import User, _now
from .call.types import UserSnapshot

DAY_S = 86400
REMEMBER_S = 365 * DAY_S
CLAIM_S = 60


def _key(user_id: int) -> str:
    return f"review-offer:{user_id}"


async def _turn(user_id: int, now: float) -> tuple[int, int] | None:
    """(offers since the person's last review, when the next was due), or None while none is due."""
    count, _, next_at = (await kv.store().get_text(_key(user_id)) or "").partition(":")
    if not (count.isdigit() and next_at.isdigit()):
        return 0, 0
    is_due = now >= int(next_at) and int(count) <= len(get_settings().review_offer_gap_days)
    return (int(count), int(next_at)) if is_due else None


async def due(user: UserSnapshot) -> bool:
    """Whether this person may be offered a review now. Spends nothing."""
    if user.review_offers_off or user.id is None or is_machine_email(user.email):
        return False
    return not get_settings().review_offer_gap_days or await _turn(user.id, time.time()) is not None


async def claim(user: UserSnapshot) -> bool:
    """Count one offer and start the gap to the next; False when a parallel call just did."""
    gaps = get_settings().review_offer_gap_days
    if not gaps:
        return True
    store, now = kv.store(), time.time()
    turn = await _turn(user.id, now)
    if turn is None or not await store.take(f"{_key(user.id)}:{turn[1]}", 1, CLAIM_S):
        return False
    unanswered = turn[0]
    gap = gaps[min(unanswered, len(gaps) - 1)]
    return await store.set_text(_key(user.id), f"{unanswered + 1}:{int(now) + gap * DAY_S}", REMEMBER_S)


async def answered(user_id: int) -> None:
    """The person had a review sent."""
    if gaps := get_settings().review_offer_gap_days:
        gap = gaps[min(1, len(gaps) - 1)]
        await kv.store().set_text(_key(user_id), f"1:{int(time.time()) + gap * DAY_S}", REMEMBER_S)


async def set_enabled(user_id: int, enabled: bool) -> None:
    async with session_maker() as db:
        user = await db.get(User, user_id)
        user.review_offers_off_at = None if enabled else user.review_offers_off_at or _now()
        await db.commit()
