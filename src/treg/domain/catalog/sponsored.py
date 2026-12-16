"""Which endpoints a sponsored call may reach: the deployment's extension lists them one by one, and
treg's public scope rule bounds them to synchronous endpoints, which the call runtime must be able to
serve and price on treg's own key."""
from __future__ import annotations

from collections.abc import Callable, Iterable

from .store import Catalog, zero_price


def in_scope(ep: dict) -> bool:
    """A synchronous endpoint: its one answer ends the call, so the extension learns what it cost."""
    return not ep.get("async") and ep.get("kind") != "routed"


def check_sponsored_endpoints(endpoint_ids: Iterable[str], cat: Catalog,
                              unservable: Callable[[dict], str | None]) -> None:
    """Refuse to start when a listed endpoint cannot be opened, naming every one and why: it is not
    in the catalog, it is out of scope, it is priced at $0 (`:free` serves it without a pool), the call runtime could never serve it on treg's key
    (`unservable`, the runtime's own reason: a method a sponsored call cannot send, a row without a
    price or that treg's key does not serve here), or its provider is a trial pool, which already
    serves a capped number of calls per team and day at no charge."""
    bad = []
    for endpoint_id in sorted(endpoint_ids):
        ep = cat.by_id.get(endpoint_id)
        if ep is None:
            bad.append(f"{endpoint_id} (unknown)")
        elif not in_scope(ep):
            bad.append(f"{endpoint_id} (out of scope)")
        elif zero_price(ep):
            bad.append(f"{endpoint_id} (priced at $0)")
        elif why := unservable(ep):
            bad.append(f"{endpoint_id} ({why})")
        elif ep["provider"] in cat.trial_pools:
            bad.append(f"{endpoint_id} (trial pool)")
    if bad:
        raise RuntimeError(f"sponsored endpoints that cannot be opened: {', '.join(bad)}")
