"""How a price reads in the price output experiments (`application.output_experiments`), on the CLI and
MCP alike. `routed_price=typical_p90` shows a routed row's typical cost per successful call and its p90
across teams (`stats.routed_costs`); `price_units=per_1k` shows a price under $0.1 per 1K of its
billing unit. Every other arm, and no arm, reads as the control output. Numeric price fields
(`usd_per_call`, `usd_range`, `cost`) are never changed: what an arm adds is text or new fields.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field

PER_1K_BELOW = 0.1
SUCCESS = "successful call"
UNIT_WORD = {"per_call": "call", "per_success": "success", "per_result": "result",
             "per call": "call", "per success": "success", "per result": "result"}
RESULT_UNITS = {"row", "record", "keyword", "domain", "page", "item", "result", "target", "post", "profile"}
_ONE_WORD = re.compile(r"[a-z_]{2,}")
_PRICE = re.compile(r"\$(\d[\d.eE-]*?)(?:-\$(\d[\d.eE-]*?))?(\+?)/([a-z_]{2,})(?!\s*\w)")


@dataclass(frozen=True)
class Estimate:
    """A routed endpoint's typical (median) and p90 cost per successful call across teams, in USD."""

    typical_usd: float
    p90_usd: float
    window_days: int


def estimate(cost: Mapping | None) -> Estimate | None:
    """The estimate a `stats.routed_costs` entry supports: a median and a p90, from rows that reach
    back over the whole window they name. None otherwise, and the row keeps its control price."""
    if not cost:
        return None
    median, p90 = cost.get("cost_per_success_median_micro"), cost.get("cost_per_success_p90_micro")
    window, start, first_day = (cost.get("distribution_window_days"), cost.get("distribution_window_start"),
                                cost.get("first_day"))
    if median is None or p90 is None or not window or not start or not first_day or first_day > start:
        return None
    return Estimate(median / 1e6, p90 / 1e6, window)


def money(usd: float) -> str:
    return f"${usd:.3g}"


def plural(unit: str) -> str:
    if unit.endswith("y") and unit[-2:-1] not in ("a", "e", "i", "o", "u", ""):
        return unit[:-1] + "ies"
    return unit + ("es" if unit.endswith("s") else "s")


def billing_unit(cost: Mapping | None) -> str:
    """The unit one quoted price buys, in the words the CLI prints."""
    cost = cost or {}
    if cost.get("display_unit"):
        return cost["display_unit"]
    kind = UNIT_WORD.get(cost.get("type") or "", "call")
    if kind == "result" and (cost.get("unit") or "") in RESULT_UNITS:
        return cost["unit"]
    return kind


def _per_1k_word(unit: str) -> str:
    return SUCCESS if unit == "success" else unit


@dataclass(frozen=True)
class Prices:
    """The caller's price arms over one page: `routed` holds the estimates to show, by routed id."""

    routed: Mapping[str, Estimate] = field(default_factory=dict)
    per_1k: bool = False

    def routed_text(self, endpoint_id: str) -> str | None:
        """`~$0.00421/successful call (p90 $0.00987, last 7 days)`, or None without an estimate."""
        est = self.routed.get(endpoint_id)
        if est is None:
            return None
        k = 1000 if self.per_1k and est.typical_usd < PER_1K_BELOW else 1
        unit = f"1K {plural(SUCCESS)}" if k > 1 else SUCCESS
        return (f"~{money(est.typical_usd * k)}/{unit} "
                f"(p90 {money(est.p90_usd * k)}, last {est.window_days} days)")

    def text(self, price: str | None) -> str | None:
        """A printed price with each `$X/unit` or `$X-$Y/unit` under $0.1 per 1K units, under
        `per_1k`; as it was otherwise."""
        if not self.per_1k or not price:
            return price

        def swap(m: re.Match) -> str:
            lo, hi, plus, unit = float(m.group(1)), m.group(2), m.group(3), _per_1k_word(m.group(4))
            top = float(hi) if hi else lo
            if top >= PER_1K_BELOW:
                return m.group(0)
            head = f"{money(lo * 1000)}-" if hi else ""
            return f"{head}{money(top * 1000)}{plus}/1K {plural(unit)}"
        return _PRICE.sub(swap, price)

    def row_price(self, endpoint_id: str, price: str) -> str | None:
        """A row's printed price: a routed row's estimate where there is one, else `price`."""
        return self.routed_text(endpoint_id) or self.text(price)

    def mcp_fields(self, endpoint_id: str, usd: float | None, usd_range: list | None,
                   cost: Mapping | None) -> dict:
        """The fields an MCP row gains beside its unchanged numeric price fields, in the order they
        follow `usd_per_call`, then those that follow `usd_range`."""
        before: dict = {}
        if (est := self.routed.get(endpoint_id)) is not None:
            if self.per_1k and est.typical_usd < PER_1K_BELOW:
                before |= {"typical_usd_per_1k_successful_calls": round(est.typical_usd * 1000, 6),
                           "p90_usd_per_1k_successful_calls": round(est.p90_usd * 1000, 6)}
            else:
                before |= {"typical_usd_per_successful_call": est.typical_usd,
                           "p90_usd_per_successful_call": est.p90_usd}
            before["price_window_days"] = est.window_days
        after: dict = {}
        word = billing_unit(cost)
        if self.per_1k and _ONE_WORD.fullmatch(word):
            unit = plural(_per_1k_word(word))
            if isinstance(usd, (int, float)) and 0 < usd < PER_1K_BELOW:
                before |= {"usd_per_1k": round(usd * 1000, 6), "per_1k_unit": unit}
            if isinstance(usd_range, list) and len(usd_range) == 2 and usd_range[1] < PER_1K_BELOW:
                after["usd_per_1k_range"] = [round(usd_range[0] * 1000, 6), round(usd_range[1] * 1000, 6)]
                before.setdefault("per_1k_unit", unit)
        return {"before": before, "after": after}


CONTROL = Prices()


def prices(arms: Mapping[str, str], routed_costs: Mapping[str, Mapping] | None = None) -> Prices:
    """The caller's `Prices`, from its arms and, under `routed_price=typical_p90`, the routed costs
    of the page's routed rows."""
    routed = ({i: est for i, cost in (routed_costs or {}).items() if (est := estimate(cost))}
              if arms.get("routed_price") == "typical_p90" else {})
    per_1k = arms.get("price_units") == "per_1k"
    return Prices(routed, per_1k) if routed or per_1k else CONTROL


def wants_routed_costs(arms: Mapping[str, str]) -> bool:
    return arms.get("routed_price") == "typical_p90"


def shape_mcp_row(row: dict, fields: dict) -> dict:
    """`row` with `fields["before"]` right after `usd_per_call` and `fields["after"]` right after
    `usd_range` (or after the first set, when the row has no range), every other key in place."""
    before, after = fields["before"], fields["after"]
    if not before and not after:
        return row
    out: dict = {}
    for key, value in row.items():
        out[key] = value
        if key == "usd_per_call":
            out |= before
            if "usd_range" not in row:
                out |= after
        elif key == "usd_range":
            out |= after
    return out
