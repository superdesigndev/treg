"""What a provider's answer says of a team's resource, for the kinds that end by themselves. The one
place a kind of resource gets a reader; every other kind has no lifetime and nothing to say."""

from __future__ import annotations

import logging
from collections.abc import Callable

from ...domain.plugins import computesdk
from ...domain.provider_resources import Facts

_READERS: dict[tuple[str, str], Callable[[object], dict | None]] = {
    ("computesdk", "sandbox"): computesdk.sandbox,
}


def read(provider: str, kind: str, upstream_id: str, document: object) -> Facts | None:
    """The facts `document` states about `upstream_id`; None when it states none, or another's. A
    reader that raises states none: a resource already made and paid for is never undone for it."""
    reader = _READERS.get((provider, kind))
    try:
        found = reader(document) if reader is not None else None
    except Exception as exc:  # noqa: BLE001 - see above; only the type is logged, never the answer
        logging.getLogger("treg.provider_resources").error(
            "%s %s facts raised %s", provider, kind, type(exc).__name__)
        return None
    if found is None or found["id"] != upstream_id:
        return None
    return Facts(expires_at=found["expires_at"], details=found["details"])


def reads(provider: str, kind: str) -> bool:
    return (provider, kind) in _READERS
