"""Which endpoints a sponsored call may reach: the deployment's extension lists them one by one, and
treg's public scope rule bounds them to synchronous endpoints, which the call runtime must be able to
serve and price on treg's own key."""
from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping

from .store import Catalog, zero_price


def in_scope(ep: dict) -> bool:
    """A synchronous endpoint: its one answer ends the call, so the extension learns what it cost."""
    return not ep.get("async") and ep.get("kind") != "routed"


def check_sponsored_endpoints(endpoint_ids: Iterable[str], cat: Catalog,
                              unservable: Callable[[dict], str | None],
                              routes: Mapping[str, Iterable[str]] | None = None) -> None:
    """Refuse to start when a listed endpoint cannot be opened, naming every one and why: a route
    (in `routes`, routed endpoint -> the children listed under it) that is not a routed endpoint, or
    a child it does not route to; or an endpoint, listed on its own or as a child, that is not
    in the catalog, it is out of scope, it is priced at $0 (`:free` serves it without a pool), the call runtime could never serve it on treg's key
    (`unservable`, the runtime's own reason: a method a sponsored call cannot send, a row without a
    price or that treg's key does not serve here), or its provider is a trial pool, which already
    serves a capped number of calls per team and day at no charge."""
    bad = []
    children: set[str] = set()
    for route, listed in sorted((routes or {}).items()):
        ep = cat.by_id.get(route)
        if ep is None or ep.get("kind") != "routed":
            bad.append(f"{route} (not a routed endpoint)")
            continue
        listed = set(listed)
        routed = set(ep.get("routed_children") or ())
        for child in sorted(listed - routed):
            if cat.id_of(child) not in routed & listed:
                bad.append(f"{child} (not routed by {route})")
        children |= listed
    for endpoint_id in sorted({*endpoint_ids, *children}):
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
