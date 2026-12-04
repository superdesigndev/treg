"""Catalog disclosure of what a call bills when the overflow relay serves it.

Same admission facts as the call path (`application.call.overflow`: mode on, a key for the
aggregator, an enabled route, Orthogonal first) minus the per-process health marks, which
change by the minute and are not a price. Empty when this deployment cannot relay the
endpoint at all; the route view is a 60 s in-process copy.
"""

from __future__ import annotations

import logging
from typing import Any

from ..config import get_settings
from ..domain.capacity.routes_view import view as overflow_routes_view

log = logging.getLogger("treg.catalog")


async def load() -> bool:
    """Load the in-process overflow route table. False when it is unavailable."""
    try:
        await overflow_routes_view.load()
    except Exception:
        log.warning("overflow routes unavailable", exc_info=True)
        return False
    return True


def fields(ep: dict, cat) -> dict[str, Any]:
    """Price of the first enabled, keyed overflow route for this endpoint, or empty."""
    settings = get_settings()
    if settings.overflow_mode != "on" or not cat.platform_eligible(ep):
        return {}
    for route in overflow_routes_view.for_endpoint(ep["id"]):
        if not settings.overflow_key_for(route.aggregator) or route.agg_price_micro is None:
            continue
        return {
            "overflow_price_usd": route.agg_price_micro / 1_000_000,
            "overflow_price_unit": route.agg_unit or "call",
            "overflow_via": route.aggregator,
        }
    return {}


async def disclose(ep: dict, cat) -> dict[str, Any]:
    settings = get_settings()
    if settings.overflow_mode != "on" or not cat.platform_eligible(ep):
        return {}
    if not await load():
        return {}
    return fields(ep, cat)


async def attach(results: list[dict], cat, *, id_key: str = "id") -> None:
    """Add overflow price fields onto each catalog row that this deployment can relay."""
    if get_settings().overflow_mode != "on" or not results:
        return
    if not await load():
        return
    for row in results:
        if not isinstance(row, dict) or row.get("kind") == "hub":
            continue
        ep = cat.by_id.get(row.get(id_key))
        if ep is not None:
            row.update(fields(ep, cat))
