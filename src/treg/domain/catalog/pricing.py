"""Price tables for catalog text, including predicates the public cost shape cannot express."""

from __future__ import annotations

import json


def _name(path: str) -> str:
    return path.split(".", 1)[-1]


def _leaf(test: dict, *, implicit: bool = False) -> str:
    name, op = _name(test["path"]), test["op"]
    if op == "equals":
        return f"{name}={test['value']}"
    if op == "in":
        words = "in " + "|".join(map(str, test["value"]))
    elif op == "contains":
        words = "contains " + json.dumps(test["value"], ensure_ascii=False)
    else:
        words = {"present": "sent", "absent": "not sent", "empty": "empty"}[op]
    return words if implicit else f"{name} {words}"


def condition_text(predicate: dict | list) -> str:
    """Render a v2 request predicate, keeping alternatives grouped within a conjunction."""
    if isinstance(predicate, list):
        return " · ".join(condition_text(p) for p in predicate)
    if "any" not in predicate:
        return _leaf(predicate)
    choices = predicate["any"]
    paths = [p.get("path") for p in choices if isinstance(p, dict)]
    if len(paths) == len(choices) and None not in paths and len(set(paths)) == 1:
        return " or ".join(_leaf(p, implicit=i > 0) for i, p in enumerate(choices))
    parts = [f"({condition_text(p)})" if isinstance(p, list) else condition_text(p) for p in choices]
    return "(" + " or ".join(parts) + ")"


def _money(value: str | float, currency: str) -> str:
    amount = f"{float(value):g}"
    return f"${amount}" if currency == "USD" else f"{amount} {currency}"


def _usage_text(usage: dict, *, native: bool) -> str:
    def meter(path: str) -> str:
        return path.removeprefix("response.") if native else path

    if usage.get("terms"):
        reported = ", ".join(meter(t["path"]) for t in usage["terms"]) + " at their rates"
    else:
        reported = meter(usage.get("path", "usage"))
    return (f"usage: the matched row is reserved; the provider's reported {reported} is what you pay, "
            "which can exceed the reserve when the provider applies a minimum charge")


def _outcome(miss: str | int, price: dict) -> str:
    if miss == "free":
        return "you pay the reserve only when the call finds something"
    if isinstance(miss, int):
        unit = price.get("unit") or "unit"
        units = f"{miss} {unit}{'' if miss == 1 else 's'}"
        if price.get("base") is not None:
            units += " plus the base fee"
        return f"you pay the reserve on success. If the call finds nothing, you pay for {units}, up to the reserve"
    return "you pay the reserve even when the call finds nothing"


def _settle_text(ep: dict, price: dict) -> str:
    native = ep.get("price") is not None
    if native:
        settle = ep.get("settle") or {}
        usage = settle.get("usage")
        reported = settle.get("reported")
        miss = (ep.get("bill") or {}).get("miss", "free")
    else:
        rule = price.get("settle")
        settle = rule if isinstance(rule, dict) else {}
        usage = price.get("usage") if rule == "usage" else None
        reported = price.get("reported_charge")
        charged = price.get("type") == "per_call" or price.get("bills_miss")
        miss = (price.get("miss_units") or "charged") if charged else "free"

    if usage is not None:
        return _usage_text(usage, native=native)
    if reported:
        if "header" in reported:
            where = f"the {reported['header']} header"
        else:
            path = reported["path"]
            where = "field " + (path.removeprefix("response.") if native else path)
        unit = reported.get("unit", "charge")
        noun = {"credit": "credits", "usd": "USD", "quota_row": "quota rows"}.get(unit, unit)
        text = (f"reported: the matched row is reserved. You pay the {noun} the provider reports in "
                f"{where}, found or not. This can exceed the reserve. ")
        if reported.get("missing") == 0:
            return text + "A missing figure costs nothing"
        if not native:
            return text + "Without a figure, a billable answer costs the fallback price"
        return text + "Without a figure, " + _outcome(miss, price)
    if "count" in settle:
        text = "count: the matched row is reserved per result. You pay for returned results"
        if price.get("base") is not None:
            base = _money(price["base"], price.get("currency", "USD"))
            text += f" plus a base fee of {base} per charged answer. An empty list adds no result charges"
        else:
            text += ". An empty list costs nothing"
        return text + ". A billable answer without the list costs the reserve"
    if "plugin" in settle:
        return "plugin: the matched row is reserved. The provider's quantities are priced at settlement"
    if miss == "free":
        return "table: the matched row is reserved at submission and charged when the task succeeds"
    if miss == "charged":
        return "table: the matched row is reserved and charged even when the call finds nothing"
    return "table: the matched row is reserved and " + _outcome(miss, price)


def price_table(ep: dict, cost: dict | None) -> dict:
    """Render from the resolved v2 price, or the served cost for a legacy row."""
    price = ep.get("price") or cost
    if not price or not price.get("table"):
        return {}
    currency = price.get("currency") or "USD"
    rows = []
    for row in price["table"]:
        if ep.get("price") is not None:
            when = condition_text(row["when"])
        else:
            when = " · ".join(f"{_name(k)}={v}" for k, v in row["when"].items())
        amount = _money(row["value"], currency)
        if row.get("times"):
            amount += f" × {_name(row['times'])}"
            if row.get("times_min") is not None:
                amount += f" (from {row['times_min']})"
        rows.append({"when": when or "any request", "price": amount})
    fallback = (price.get("fallback") or {}).get("value")
    if fallback is not None:
        ceiling = all(float(row["value"]) <= float(fallback) for row in price["table"])
        rows.append({"when": "fallback (ceiling)" if ceiling else "fallback", "price": _money(fallback, currency)})
    return {"price_table": rows, "settle": _settle_text(ep, price)}
