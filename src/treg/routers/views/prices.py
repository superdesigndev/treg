"""How a price reads in the price output experiments (`application.output_experiments`), on the CLI and
MCP alike. `routed_price=typical_p90` shows a routed row's typical cost per successful call and its p90
across teams (`stats.routed_costs`); `price_units=per_1k` shows every price of one answer per 1K of its
billing unit when their median is under $0.1, and none otherwise. Every other arm, and no arm, reads as
the control output. In a non-control arm an MCP row also carries `price`, the text the CLI prints;
numeric price fields (`usd_per_call`, `usd_range`, `cost`) never change.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from decimal import Decimal
from statistics import median

PER_1K_BELOW = 0.1
_PRICE = re.compile(r"\$(\d[\d.eE-]*?)(?:-\$(\d[\d.eE-]*?))?(\+?)/(?!second\b)([A-Za-z_]{2,})(?!\s*\w)")


@dataclass(frozen=True)
class Estimate:
    """A routed endpoint's typical (median) and p90 cost per successful call across teams, in USD."""

    typical_usd: float
    p90_usd: float


def estimate(cost: Mapping | None) -> Estimate | None:
    """The estimate a `stats.routed_costs` entry supports: a median and a p90, from rows that reach
    back over the whole window they name. None otherwise, and the row keeps its control price."""
    if not cost:
        return None
    typical, p90 = cost.get("cost_per_success_median_micro"), cost.get("cost_per_success_p90_micro")
    window, start, first_day = (cost.get("distribution_window_days"), cost.get("distribution_window_start"),
                                cost.get("first_day"))
    if typical is None or p90 is None or not window or not start or not first_day or first_day > start:
        return None
    return Estimate(typical / 1e6, p90 / 1e6)


def money(usd: float) -> str:
    """Three significant digits, never in exponent form."""
    return f"${Decimal(f'{usd:.3g}'):f}"


def plural(unit: str) -> str:
    if unit.endswith("y") and unit[-2:-1] not in ("a", "e", "i", "o", "u", ""):
        return unit[:-1] + "ies"
    return unit + ("es" if unit.endswith("s") else "s")


def _tops(text: str | None) -> list[float]:
    return [float(m.group(2) or m.group(1)) for m in _PRICE.finditer(text or "")]


@dataclass(frozen=True)
class Prices:
    """The caller's price arms over one answer: `routed` holds the estimates to show, by routed id;
    `per_1k` is whether this answer shows its prices per 1K units."""

    routed: Mapping[str, Estimate] = field(default_factory=dict)
    per_1k: bool = False
    active: bool = False

    def routed_text(self, endpoint_id: str) -> str | None:
        """`~$0.00421/success (p90 $0.00987)`, or None without an estimate."""
        est = self.routed.get(endpoint_id)
        if est is None:
            return None
        k, unit = (1000, "1K successes") if self.per_1k else (1, "success")
        return f"~{money(est.typical_usd * k)}/{unit} (p90 {money(est.p90_usd * k)})"

    def text(self, price: str | None) -> str | None:
        """A printed price with each `$X/unit` or `$X-$Y/unit` per 1K units, where the answer shows
        them so; as it was otherwise."""
        if not self.per_1k or not price:
            return price

        def swap(m: re.Match) -> str:
            lo, hi, plus, unit = m.groups()
            span = "-".join(money(float(usd) * 1000) for usd in (lo, hi) if usd)
            return f"{span}{plus}/1K {plural(unit)}"
        return _PRICE.sub(swap, price)

    def row_price(self, endpoint_id: str, price: str) -> str | None:
        """A row's printed price: a routed row's estimate where there is one, else `price`."""
        return self.routed_text(endpoint_id) or self.text(price)


CONTROL = Prices()


def prices(arms: Mapping[str, str], page: Iterable[tuple[str | None, str | None]],
           routed_costs: Mapping[str, Mapping] | None = None) -> Prices:
    """The caller's `Prices` for one answer: from its arms, the prices the answer shows (`page`:
    each once, as its tool's id and its control text) and, under `routed_price=typical_p90`, the routed costs of its routed ids."""
    typical, per_1k = wants_routed_costs(arms), arms.get("price_units") == "per_1k"
    if not (typical or per_1k):
        return CONTROL
    routed = {i: est for i, cost in (routed_costs or {}).items() if (est := estimate(cost))} if typical else {}
    tops = [top for endpoint_id, text in page
            for top in ([routed[endpoint_id].typical_usd] if endpoint_id in routed else _tops(text))] if per_1k else []
    return Prices(routed, bool(tops) and median(tops) < PER_1K_BELOW, True)


def wants_routed_costs(arms: Mapping[str, str]) -> bool:
    return arms.get("routed_price") == "typical_p90"


def with_price(fields: dict, price: str | None, *, after: str) -> dict:
    """`fields` with `price` right after the key `after` (at the end without it), every other key in
    place."""
    if after not in fields:
        return fields | {"price": price}
    out: dict = {}
    for key, value in fields.items():
        out[key] = value
        if key == after:
            out["price"] = price
    return out
