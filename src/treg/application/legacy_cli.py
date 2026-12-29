"""The weekly refusal that asks a person on a Python CLI before 0.31 to run `treg update`."""
from __future__ import annotations

import hashlib

from .. import analytics, client_notice
from ..config import get_settings
from ..infra import kv

EVENT = "cli_update_prompted"
EVERY_S = 7 * 24 * 3600


async def refuses_search(email: str, team: str, *, client: str, version: str) -> bool:
    """Whether to refuse this search. The first search in `EVERY_S` records which side of the share
    the person is on, so both sides can be compared; a store that cannot answer refuses nobody."""
    percent = get_settings().cli_legacy_search_refusal_percent
    if percent <= 0:
        return False
    person = hashlib.sha256(email.strip().lower().encode()).hexdigest()
    if not await kv.store().take(f"treg:legacy-cli-search:v1:{person}", 1, EVERY_S):
        return False
    refused = client_notice.in_share("legacy-search-refusal", person, percent)
    analytics.capture(email, EVENT, {"refused": refused, "client": client or None,
                                     "client_version": version or None}, groups={"team": team})
    return refused
