"""Which endpoints a sponsored call may reach: the deployment's extension lists them one by one, and
treg's public scope rule bounds them to synchronous endpoints with a fixed price per call, which the
call runtime must be able to serve on treg's own key and charge as listed."""
from __future__ import annotations

from collections.abc import Callable, Iterable

from .store import Catalog

_FIXED_PRICE_KEYS = frozenset({
    "type", "value", "currency", "per", "unit", "display", "bills_miss", "flat",
    "note", "source", "source_url", "checked", "confidence",
})


def fixed_price_per_call(ep: dict) -> bool:
    """A synchronous endpoint whose public price is the whole cost of one call before it is made.
    Any cost key outside `_FIXED_PRICE_KEYS` (a table, a reserve, a reported or settled charge, a
    modifier) makes the price depend on the request or the answer."""
    cost = ep.get("cost")
    if not isinstance(cost, dict) or ep.get("async") or ep.get("kind") == "routed":
        return False
    value = cost.get("value")
    return (cost.get("type") in ("per_call", "per_success")
            and cost.keys() <= _FIXED_PRICE_KEYS
            and (cost.get("unit") or "call") == "call"
            and (cost.get("per") or 1) == 1
            and isinstance(value, int | float) and not isinstance(value, bool) and value > 0
            and not (cost.get("display") or {}).get("variable"))


def check_sponsored_endpoints(endpoint_ids: Iterable[str], cat: Catalog,
                              unservable: Callable[[dict], str | None]) -> None:
    """Refuse to start when a listed endpoint cannot be opened, naming every one and why: it is not
    in the catalog, it is out of scope, the call runtime could never serve it at its listed price
    (`unservable`, the runtime's own reason: a method a sponsored call cannot send, a row treg's key
    does not serve here, a charge read off the provider's answer), or its provider is a trial pool,
    which already serves a capped number of calls per team and day at no charge."""
    bad = []
    for endpoint_id in sorted(endpoint_ids):
        ep = cat.by_id.get(endpoint_id)
        if ep is None:
            bad.append(f"{endpoint_id} (unknown)")
        elif not fixed_price_per_call(ep):
            bad.append(f"{endpoint_id} (out of scope)")
        elif why := unservable(ep):
            bad.append(f"{endpoint_id} ({why})")
        elif ep["provider"] in cat.trial_pools:
            bad.append(f"{endpoint_id} (trial pool)")
    if bad:
        raise RuntimeError(f"sponsored endpoints that cannot be opened: {', '.join(bad)}")
