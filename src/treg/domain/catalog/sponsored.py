"""Which endpoints a sponsored call may reach: the deployment's extension opens them, and treg's
public scope rule bounds them to synchronous endpoints with a fixed price per call."""
from __future__ import annotations

import logging

from ... import policy
from .store import Catalog

_log = logging.getLogger("treg")

_FIXED_PRICE_KEYS = frozenset({
    "type", "value", "currency", "per", "unit", "display", "bills_miss",
    "note", "source", "source_url", "checked", "confidence",
})
_warned: set[str] = set()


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


def is_sponsored(ep: dict, cat: Catalog) -> bool:
    """The extension opens the endpoint and it is in scope. A trial-pool provider is out of scope:
    it already serves a capped number of calls per team and day at no charge. An endpoint the
    extension opens out of scope is logged once per process and is not sponsored."""
    if not policy.registry.is_sponsored_endpoint(ep["id"]):
        return False
    if ep["provider"] not in cat.trial_pools and fixed_price_per_call(ep):
        return True
    if ep["id"] not in _warned:
        _warned.add(ep["id"])
        _log.warning("event=sponsored_out_of_scope endpoint=%s", ep["id"])
    return False
