"""Stable, non-reversible handles on one caller, for records that must group a caller's actions
without naming them."""
from __future__ import annotations

import hashlib


def caller_key(token: str) -> str | None:
    """A handle on one bearer: the discovery events' distinct id, and the search experiment's arm
    key where the caller's identity did not resolve."""
    return hashlib.sha256(token.encode()).hexdigest()[:16] if token else None


def identity_key(org_id: int | None, email: str | None) -> str | None:
    """A handle on WHO the caller is, where a search resolved it: an OAuth grant's token rotates
    hourly, and a caller keyed by `caller_key` would change with it."""
    if org_id is None or not email:
        return None
    return hashlib.sha256(f"{org_id}\x1f{email.strip().lower()}".encode()).hexdigest()[:16]
