"""What a call to a v2 row holds and settles at: its `price`, `reserve`, `settle` and `bill`, in the
settlement order of catalog schema v2. Pure: no session, no network; reads only the catalog."""

from __future__ import annotations

import json
import math
import re
from decimal import ROUND_CEILING, ROUND_HALF_UP, Decimal, InvalidOperation
from urllib.parse import parse_qsl

from ...config import get_settings
from ...domain import plugins
from ...domain.catalog import outcome as outcomes
from ...domain.catalog import params
from ...domain.catalog.schema.paths import holds, leaf_paths, parse_path, relative, select
from ...domain.money import settlement as settlement_basis
from .types import ResolutionFailed

_MICRO = Decimal(1_000_000)


def _micro_up(amount: Decimal) -> int:
    return max(0, int(amount.to_integral_value(rounding=ROUND_CEILING)))


def _rate(cat, provider: str, currency: str, unit: str | None = None) -> float | None:
    """USD of one unit of `currency`: a currency's fx rate, the provider's credit or meter rate."""
    if currency in ("USD", "usd"):
        return 1.0
    return (cat.credit_rates.get(provider) if currency == "credit"
            else cat.unit_rates.get(provider, {}).get(str(unit or "")) if currency == "unit"
            else cat.fx.get(currency))


def currency_micro(cat, provider: str, currency: str, unit: str | None = None) -> Decimal | None:
    """Micro-USD of one unit of `currency`, frozen when the call is resolved; None when unknown."""
    rate = _rate(cat, provider, currency, unit)
    return None if rate is None else Decimal(str(rate)) * _MICRO


def _meter(unit: str) -> tuple[str, str | None]:
    """The currency a reported or usage `unit` names: usd, the provider's credit, or a meter."""
    return ("usd", None) if unit == "usd" else ("credit", None) if unit == "credit" else ("unit", unit)


def request_document(ep: dict, request_data: dict, *, defaults: bool) -> dict:
    """The caller's request as v2 request paths read it: `body`, and `query` holding the path
    parameters too. With `defaults`, declared input defaults are applied and values are coerced by
    their declared type, as price tables compare them; a body that is not a JSON object is as sent."""
    values = settlement_basis.with_defaults(request_data, ep.get("input") or {}) if defaults else request_data
    body = request_data.get("body")
    return {"body": values.get("body") if isinstance(body, dict) or not body else body,
            "query": {**(values.get("queryParams") or {}), **(values.get("pathParams") or {})}}


def _input_spec(input_schema: dict, path: str) -> dict:
    location, _, rest = path.partition(".")
    for block in (("body",) if location == "body" else ("queryParams", "pathParams")):
        spec = settlement_basis.spec_for(input_schema, f"{block}.{rest}")
        if spec:
            return spec
    return {}


def _block(price: dict, request: dict, input_schema: dict, rate: Decimal) -> Decimal:
    """Micro-USD of `per` units: the value, or the first table row whose conditions hold."""
    if price.get("table") is None:
        return Decimal(price["value"]) * rate
    for row in price["table"]:
        if not holds(row["when"], request):
            continue
        if not row.get("times"):
            return Decimal(row["value"]) * rate
        found = select(row["times"], request)
        times = settlement_basis.bounded_multiplier(found[0] if found else None,
                                                     _input_spec(input_schema, row["times"]))
        if times is None:
            break
        return Decimal(row["value"]) * Decimal(str(times)) * rate
    return Decimal(price["fallback"]["value"]) * rate


def table_price(ep: dict, request_data: dict) -> Decimal:
    """What a price table holds for `request_data`, in the table's own currency per `per` units:
    the first row whose conditions hold, else the fallback, by the matcher the hold uses in either
    spelling (a v2 row's `_block`, today's `table_amount_micro`). The catalog quotes a table at
    this price for its default request (`catalog.store.configure_table_price`)."""
    if "bill" in ep:
        return _block(ep["price"], request_document(ep, request_data, defaults=True),
                      ep.get("input") or {}, Decimal(1))
    micro = settlement_basis.table_amount_micro(ep["cost"], request_data, ep.get("input") or {}, 1_000_000)
    return Decimal(micro) / _MICRO


def amount(terms: dict, units: int | float | Decimal) -> int:
    """What `units` cost at the frozen unit price: whole `per` blocks when the price rounds up."""
    per = Decimal(terms["per"])
    blocks = Decimal(str(units)) / per
    if terms["round"] == "up":
        blocks = blocks.to_integral_value(rounding=ROUND_CEILING)
    return _micro_up(blocks * Decimal(terms["block_micro"]))


def _base(terms: dict, times: int | float = 1) -> int:
    """`price.base`, `times` over, at the frozen rate; 0 on a row without one."""
    base = terms.get("base_micro")
    return 0 if base is None else _micro_up(Decimal(str(times)) * Decimal(base))


def miss_units_micro(terms: dict, rule: int) -> int:
    """A numeric bill.miss at the request's matched rate, before the hold cap."""
    return amount(terms, rule) + _base(terms)


def _priced(terms: dict, quantity: object) -> int | None:
    """A plugin's quantity priced: a number at the unit price, or `{rate: quantity}` at the frozen
    rates. On a row with `price.base`, a number bills the base once and `{units: n, base: k}` bills
    n units and the base k times. None when the quantity is not one."""
    if terms.get("base_micro") is not None:
        if isinstance(quantity, dict):
            units, times = quantity.get("units"), quantity.get("base")
            if set(quantity) != {"units", "base"} or not _count(units) or not _count(times):
                return None
            return amount(terms, units) + _base(terms, times)
        return amount(terms, quantity) + _base(terms) if _count(quantity) else None
    if terms.get("rates_micro") is not None:
        if not isinstance(quantity, dict):
            return None
        total = Decimal(0)
        for name, count in quantity.items():
            if name not in terms["rates_micro"] or not _count(count):
                return None
            total += Decimal(str(count)) * Decimal(terms["rates_micro"][name])
        return _micro_up(total)
    return amount(terms, quantity) if _count(quantity) else None


def _count(value: object) -> bool:
    return (isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)
            and value >= 0)


def _rows(rule: dict, request: dict) -> int | None:
    """Rows the caller asks for, clamped to [1, max]; the default when the request lacks them, and
    None when there is no default to fall back on."""
    top = int(rule["max"])
    found = select(rule["param"], request) if rule.get("param") else []
    value = found[0] if found else None
    raw = str(value).strip() if value is not None and not isinstance(value, list) else ""
    if raw.isascii() and raw.isdigit():
        return top if len(raw.lstrip("0")) > len(str(top)) else max(1, min(int(raw.lstrip("0") or "0"), top))
    return int(rule["default"]["value"]) if rule.get("default") else None


def _whole(value: object, top: int | None, low: int = 1) -> bool:
    """A count parameter's value is a whole number from `low` to `top`, or of at least `low` when `top`
    is None: a JSON integer, or ASCII digits."""
    if isinstance(value, str) and value.isascii() and value.isdigit():
        digits = value.lstrip("0")
        if len(digits) > len(str(low if top is None else top)):
            return top is None
        value = int(digits or "0")
    return isinstance(value, int) and not isinstance(value, bool) and low <= value and (top is None or value <= top)


def _invalid(ep: dict, parameter: str, rule: str, message: str) -> ResolutionFailed:
    return ResolutionFailed("catalog_parameter_invalid", status_code=400, rule=rule, detail={
        "error": "catalog_parameter_invalid", "endpoint_id": ep["id"], "parameter": parameter,
        "message": message})


def require_request(ep: dict, request_data: dict) -> None:
    """On treg's key, before anything is held: a parameter whose declared type is not a list is sent
    at most once, and a `reserve.rows` count the request carries is a whole number from 1 to its
    max (an absent one takes the default). The value itself is never echoed."""
    inputs = ep.get("input") or {}
    declared = {**(inputs.get("pathParams") or {}), **(inputs.get("queryParams") or {})}
    for block in ("queryParams", "pathParams"):
        for name, value in (request_data.get(block) or {}).items():
            spec = declared.get(name)
            if isinstance(value, list) and isinstance(spec, dict) and not params.takes_list(spec):
                raise _invalid(ep, name, "repeat", f"{ep['id']} takes {name} once")
    rule = (ep.get("reserve") or {}).get("rows")
    if rule and rule.get("param"):
        found = select(rule["param"], request_document(ep, request_data, defaults=False))
        if found and found[0] is not None and not _whole(found[0], int(rule["max"])):
            raise _invalid(ep, rule["param"], "range",
                           f"{ep['id']} needs {rule['param']}: a whole number from 1 to {rule['max']}")


def _body_names(request_data: dict, raw_body: bytes) -> set[str]:
    """The top-level names a request body carries: a JSON object's keys, else the names of a
    form-encoded body. Any other body names nothing."""
    body = request_data.get("body")
    if isinstance(body, dict) and body:
        return set(body)
    if not raw_body:
        return set()
    try:
        pairs = parse_qsl(raw_body.decode("ascii"), keep_blank_values=True, strict_parsing=True)
    except (UnicodeDecodeError, ValueError):
        return set()
    return {name.removesuffix("[]") for name, _ in pairs}


def _require_exact_name(ep: dict, paths: list[str], request_data: dict) -> None:
    """Refuse a JSON body key that spells one of the counted body fields in another case: a provider
    that reads keys in any case would bill a count the hold never saw."""
    body = request_data.get("body")
    counted = {path.split(".")[1] for path in paths if path.startswith("body.")}
    folded = {name.casefold(): name for name in counted}
    for key in body if isinstance(body, dict) else ():
        name = folded.get(str(key).casefold())
        if name is not None and key not in counted:
            raise _invalid(ep, f"body.{name}", "undeclared", f"{ep['id']} reads {name} spelled exactly so")


def require_rows(ep: dict, request_data: dict, raw_body: bytes = b"") -> None:
    """On treg's key, a `reserve.rows` with no default refuses a request without its parameter,
    one with `platform_max` refuses a count above it, and one whose parameter is a query path
    refuses a body that carries the same name, before anything is held."""
    rule = (ep.get("reserve") or {}).get("rows")
    if not rule:
        return
    param = rule.get("param") or ""
    if param.startswith("query.") and param.removeprefix("query.") in _body_names(request_data, raw_body):
        name = param.removeprefix("query.")
        raise _invalid(ep, f"body.{name}", "platform",
                       f"{ep['id']} reads {name} from the query on treg's key; send it as the query "
                       f"parameter {name}, not in the body")
    if param and not rule.get("default"):
        _require_exact_name(ep, [param], request_data)
    top = int(rule.get("platform_max") or rule["max"])
    rows = _rows(rule, request_document(ep, request_data, defaults=False))
    if rows is None:
        raise _invalid(ep, rule["param"], "required",
                       f"{ep['id']} needs {rule['param']}: a whole number from 1 to {top}")
    if rows > top:
        raise _invalid(ep, rule["param"], "platform",
                       f"{ep['id']} takes {rule['param']} from 1 to {top} on treg's key; page for "
                       "more or connect your own key")


def require_rates(ep: dict, cat) -> None:
    """On treg's key, a row whose price, reported charge or usage meter is in a credit or meter
    fx.yaml has no rate for refuses the call before anything is held."""
    price_ = ep.get("price") or {}
    settle = ep.get("settle") or {}
    needed = [(price_.get("currency", "USD"), price_.get("unit"))] \
        if price_.get("value") is not None or price_.get("table") is not None or price_.get("rates") else []
    needed += [_meter(settle[form]["unit"]) for form in ("reported", "usage") if form in settle]
    for currency, unit in needed:
        if _rate(cat, ep["provider"], currency, unit) is None:
            name = f"{ep['provider']} {unit if currency == 'unit' else currency}"
            raise ResolutionFailed("catalog_price_invalid", status_code=503, detail={
                "error": "catalog_price_invalid", "endpoint_id": ep["id"], "rate": name,
                "message": f"{ep['id']} could not be priced: fx.yaml has no rate for {name}"})


def _entity_total(rule: dict, request: dict) -> int:
    paths = rule["from"] if isinstance(rule["from"], list) else [rule["from"]]
    total = 0
    for path in paths:
        for value in select(path, request):
            for item in value if isinstance(value, list) else [value]:
                if isinstance(item, str):
                    parts = item.split(",") if path.startswith("query.") else [item]
                    total += sum(1 for part in parts if part.strip())
                elif item is not None:
                    total += 1
    return total


def _entities(rule: dict, request: dict) -> int:
    return max(1, min(_entity_total(rule, request), int(rule.get("max") or 10_000)))


def require_entities(ep: dict, request_data: dict) -> None:
    """On treg's key, a request naming more `reserve.entities` than the row's max is refused
    before anything is held: the hold stops at the max, so the rest would go unheld. With
    `required`, so is one in which none can be counted, or whose body holds something else where
    the row declares a list."""
    rule = (ep.get("reserve") or {}).get("entities")
    if not rule:
        return
    top = int(rule.get("max") or 10_000)
    request = request_document(ep, request_data, defaults=False)
    total = _entity_total(rule, request)
    if rule.get("required"):
        paths = rule["from"] if isinstance(rule["from"], list) else [rule["from"]]
        _require_exact_name(ep, paths, request_data)
        fields = (ep.get("input") or {}).get("body") or {}
        unlisted = [path for path in paths if path.startswith("body.") and path.count(".") == 1
                    and params.takes_list(fields.get(path.split(".")[1]) or {})
                    and any(value is not None and not isinstance(value, list) for value in select(path, request))]
        if unlisted or total == 0:
            named = " or ".join(path.split(".", 1)[1] for path in paths)
            raise _invalid(ep, (unlisted or paths)[0], "type" if unlisted else "required",
                           f"{ep['id']} needs a list with at least one item in {named} on treg's key")
    if total > top:
        raise ResolutionFailed("catalog_parameter_invalid", status_code=400, rule="platform", detail={
            "error": "catalog_parameter_invalid", "endpoint_id": ep["id"], "parameter": rule["from"],
            "message": f"{ep['id']} takes at most {top} inputs per call on treg's key; split the "
                       "request or connect your own key"})


_DECIMAL = re.compile(r"[0-9]+(?:\.[0-9]+)?")


def money_micro(ep: dict, request_data: dict) -> int | None:
    """RAW micro-USD of the spend cap a `reserve.money` row's request names: its parameter sent
    once as a plain ASCII decimal above 0 and at most `max`, else None."""
    rule = (ep.get("reserve") or {}).get("money")
    if not rule:
        return None
    found = select(rule["param"], request_document(ep, request_data, defaults=False))
    raw = found[0] if found else None
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        raw = str(raw)
    if not isinstance(raw, str) or not _DECIMAL.fullmatch(raw):
        return None
    value = Decimal(raw)
    return _micro_up(value * _MICRO) if 0 < value <= Decimal(rule["max"]) else None


def money_floor_micro(ep: dict, cat) -> int:
    """The least spend cap a `reserve.money` row takes on treg's key: with
    `settle.hold_within_units`, the base and one unit more than those units, so an answer that
    bills only its base is not taken for one that reached the cap; else 1."""
    within = (ep.get("settle") or {}).get("hold_within_units")
    if not within:
        return 1
    _hold, _unit, _credit, terms = price(ep, cat, {})
    return _base(terms) + amount(terms, int(within) + 1)


def require_money(ep: dict, cat, request_data: dict) -> None:
    """On treg's key, a `reserve.money` row refuses a request whose spend cap is missing, not a
    plain decimal, above `max` or below the floor, before anything is held."""
    rule = (ep.get("reserve") or {}).get("money")
    if not rule:
        return
    cap, floor = money_micro(ep, request_data), money_floor_micro(ep, cat)
    if cap is None or cap < floor:
        name = rule["param"]
        raise _invalid(ep, name, "platform",
                       f"{ep['id']} needs {name} on treg's key: the spend cap in USD, from "
                       f"{Decimal(floor) / _MICRO:f} to {Decimal(rule['max']):f}")


def require_plugin_max(ep: dict, cat, request_data: dict) -> None:
    """On treg's key, a request a `reserve.plugin` prices above the row's `max` is refused before
    anything is held: the hold stops at the max, and a reported settle is not capped by it."""
    reserve = ep.get("reserve") or {}
    if "plugin" not in reserve:
        return
    _hold, _unit, _credit, terms = price(ep, cat, request_data)
    quantity = plugins.call(reserve["plugin"], ep["provider"], plugin_request(ep, request_data))
    asked = _priced(terms, quantity)
    if asked is not None and asked > int(terms["count_max_micro"]):
        raise ResolutionFailed("catalog_parameter_invalid", status_code=400, rule="platform", detail={
            "error": "catalog_parameter_invalid", "endpoint_id": ep["id"], "parameter": "body",
            "message": f"{ep['id']} asks for more than one call on treg's key can hold; ask for less "
                       "or connect your own key"})


def plugin_request(ep: dict, request_data: dict) -> plugins.Request:
    raw = request_document(ep, request_data, defaults=False)
    return plugins.Request(method=ep.get("method") or "GET", query=raw["query"], body=raw["body"])


def price(ep: dict, cat, request_data: dict) -> tuple[int, int, int, dict]:
    """(hold, unit, reported-credit unit, terms) for a call to a v2 row, in RAW micro-USD.

    The hold is the reserved units at the matched unit price. `unit` is one `price.value` (a
    table's fallback), the scalar the views show. `terms` is everything the settle reads, frozen
    here so the answer is billed at the rates in force when the call was resolved."""
    price_ = ep.get("price") or {}
    provider = ep["provider"]
    rate = currency_micro(cat, provider, price_.get("currency", "USD"), price_.get("unit"))
    if rate is None or (price_.get("value") is None and price_.get("table") is None and not price_.get("rates")):
        # Unpriced or an unknown rate: nothing to hold, and treg's key never serves it.
        rate = Decimal(0)
    request = request_document(ep, request_data, defaults=True)
    raw = request_document(ep, request_data, defaults=False)
    rates = price_.get("rates")
    terms = {
        "provider": provider, "method": ep.get("method") or "GET",
        "per": int(price_.get("per", 1)), "round": price_.get("round"),
        "block_micro": None if rates else str(_block(price_, request, ep.get("input") or {}, rate)
                                              if rate else Decimal(0)),
        "rates_micro": {name: str(Decimal(v) * rate) for name, v in rates.items()} if rates else None,
        "base_micro": str(Decimal(price_["base"]) * rate) if price_.get("base") is not None else None,
        "reported_micro": None,
        **{key: ep.get(key) for key in ("expect", "error", "miss", "bill", "settle")},
    }
    reported = (ep.get("settle") or {}).get("reported")
    if reported is not None:
        unit_rate = currency_micro(cat, provider, *_meter(reported["unit"]))
        shares = get_settings().reported_charge_list_share
        share = shares.get(ep["id"], shares.get(provider, Decimal(1)))
        terms["reported_micro"] = None if unit_rate is None else str(unit_rate / share)
    if tiers := (ep.get("settle") or {}).get("tiers"):
        terms["tiers_micro"] = [_micro_up(Decimal(tier["value"]) * rate) for tier in tiers]
    if _reads_request(ep):
        terms.update(request=request_data, input=ep.get("input") or {})
    reserve = ep.get("reserve") or {}
    if "plugin" in reserve:
        quantity = plugins.call(reserve["plugin"], provider, plugin_request(ep, request_data))
        held = _priced(terms, quantity)
        if held is None:
            raise ResolutionFailed("catalog_price_invalid", status_code=503, detail={
                "error": "catalog_price_invalid", "endpoint_id": ep["id"],
                "message": f"{ep['id']} could not price this request"})
        terms["count_max_micro"] = _micro_up(Decimal(reserve["max"]) * rate)
        hold = min(held, terms["count_max_micro"])
    elif "money" in reserve:
        # The caller's spend cap, which the provider enforces on every charge the run makes, the
        # base included; a request without a readable cap (refused on treg's key) holds the most
        # the row takes.
        cap = money_micro(ep, request_data)
        hold = _micro_up(Decimal(reserve["money"]["max"]) * _MICRO) if cap is None else cap
    else:
        units = ((_rows(reserve["rows"], raw) or 1) if "rows" in reserve
                 else _entities(reserve["entities"], raw) if "entities" in reserve else 1)
        hold = amount(terms, units) + _base(terms)
        top = (reserve.get("rows") or reserve.get("entities") or {}).get("max")
        if top is not None:
            terms["count_max_micro"] = amount(terms, int(top)) + _base(terms)
    scalar = (price_.get("value") if price_.get("value") is not None
              else (price_.get("fallback") or {}).get("value"))
    unit = _micro_up(Decimal(scalar) * rate) if scalar is not None else 0
    credit = cat.credit_rates.get(provider)
    credit_unit = (settlement_basis.ceil_micro(credit, 1_000_000)
                   if credit and "credit" in (price_.get("currency"), (reported or {}).get("unit")) else 0)
    return hold, unit, credit_unit, terms


def worst_case_micro(ep: dict, cat) -> int:
    """RAW micro-USD of a v2 row's `settle.worst_case` in its price's currency, 0 when it declares
    none or the currency has no rate."""
    worst = (ep.get("settle") or {}).get("worst_case")
    price_ = ep.get("price") or {}
    rate = currency_micro(cat, ep["provider"], price_.get("currency", "USD"), price_.get("unit"))
    return 0 if worst is None or rate is None else _micro_up(Decimal(worst) * rate)


def _reads_request(ep: dict) -> bool:
    free_when = (ep.get("bill") or {}).get("free_when")
    named = [ep.get(key) or {} for key in ("reserve", "settle", "error", "miss")]
    return (free_when is not None and any(not p.startswith("response") for p in leaf_paths(free_when))) \
        or any({"plugin", "ok_plugin"} & rule.keys() for rule in named)


def basis(cat, ep: dict, hold: int, *, terminal: bool) -> dict:
    """The frozen basis in the vocabulary both spellings share: `usage` freezes the meters a usage
    settle reads, as today's spelling does; every other v2 settle is `observed` (the answer decides,
    else the hold)."""
    usage = (ep.get("settle") or {}).get("usage")
    when = "terminal" if terminal else "response"
    if usage is None:
        return {"when": when, "amount": {"kind": "observed"}, "fallback_micro": hold, "reserve_micro": hold}
    amount_ = {"kind": "usage", "unit": usage["unit"], **(
        {"terms": [{"path": relative(t["path"]), "rate": float(t["rate"])} for t in usage["terms"]]}
        if "terms" in usage else {"path": relative(usage["path"])}),
        **({"missing": 0} if usage.get("missing") == 0 else {})}
    meter = _rate(cat, ep["provider"], *_meter(usage["unit"]))
    if meter:
        amount_["unit_micro"] = settlement_basis.ceil_micro(meter, 1_000_000)
    price_ = ep.get("price") or {}
    fallback = (price_.get("fallback") or {}).get("value")
    rate = _rate(cat, ep["provider"], price_.get("currency", "USD"), price_.get("unit"))
    if (submission := usage.get("submission")) is not None:
        amount_["non_deferred_charge"] = {"path": relative(submission["path"]), "micro": _micro_up(
            Decimal(submission["value"]) * Decimal(str(rate or 0)) * _MICRO)}
    fallback_micro = hold if fallback is None or rate is None else settlement_basis.ceil_micro(
        float(fallback), settlement_basis.ceil_micro(rate, 1_000_000))
    return {"when": when, "amount": amount_, "fallback_micro": fallback_micro, "reserve_micro": hold}


def document(body: bytes) -> object:
    try:
        return json.loads(body) if body else None
    except (ValueError, UnicodeDecodeError, RecursionError):
        return None


def _last_line(raw: bytes) -> object:
    """The last line of an NDJSON stream, which a usage meter reads when it closes with a summary."""
    last = next((line for line in reversed(raw.splitlines()) if line.strip()), b"")
    return document(last)


def reported(terms: dict, doc: object, headers=None, *, archived: bool = False) -> int | None:
    """What the provider's own charge for this answer bills, after `scale` and at the frozen
    `reported_micro`, or None when it is unreadable.
    An `archived` answer is stored bytes without the provider's headers, so a header figure is
    unknown on it: None, whatever `missing` says."""
    rule = (terms.get("settle") or {}).get("reported")
    if rule is None or terms.get("reported_micro") is None:
        return None
    if "header" in rule and archived:
        return None
    if "header" in rule:
        raw = headers.get(rule["header"]) if headers is not None else None
    else:
        found = select(rule["path"], {"response": doc})
        raw = found[0] if found else None
    if raw is None and rule.get("missing") == 0:
        return 0
    if isinstance(raw, bool) or not isinstance(raw, (int, float, str)):
        return None
    try:
        figure = Decimal(str(raw).strip()) * Decimal(str(rule.get("scale", 1)))
        if not figure.is_finite() or figure < 0:
            return None
        return int((figure * Decimal(terms["reported_micro"])).quantize(Decimal(1), rounding=ROUND_HALF_UP))
    except (InvalidOperation, ValueError):
        return None


def _evidence(terms: dict, hold: int, doc: object, request: plugins.Request | None,
              answer: plugins.Answer | None) -> int | None:
    """What a `count` or `plugin` settle reads off this answer, capped at the row's declared
    maximum (its `reserve` max at the unit price), or at the hold when the row declares none."""
    read = _uncapped(terms, doc, request, answer)
    if read is None:
        return None
    found, units = read
    within = (terms.get("settle") or {}).get("hold_within_units")
    if within and units and found + amount(terms, int(within)) >= hold:
        return hold
    cap = terms.get("count_max_micro")
    return min(found, hold if cap is None else int(cap))


def _uncapped(terms: dict, doc: object, request: plugins.Request | None,
              answer: plugins.Answer | None) -> tuple[int, float] | None:
    """The bill a `count` or `plugin` settle reads off this answer, and how many units it counts."""
    settle = terms.get("settle") or {}
    if "count" in settle:
        path = settle["count"]["path"]
        found = select(path, {"response": doc})
        if parse_path(path).many:
            if not _lists_readable(path, doc):
                return None
        elif not found or not isinstance(found[0], list):
            return None
        else:
            found = found[0]
        units = sum(item is not None for item in found)
        return amount(terms, units) + _base(terms), units
    if "plugin" in settle:
        quantity = plugins.call(settle["plugin"], terms["provider"], request, answer)
        found = _priced(terms, quantity)
        return None if found is None else (found, _units(quantity))
    return None


def _units(quantity: object) -> float:
    """How many units a plugin quantity `_priced` accepted counts, the base aside."""
    if isinstance(quantity, dict):
        return quantity["units"] if set(quantity) == {"units", "base"} else sum(quantity.values())
    return quantity


def _lists_readable(path: str, doc: object) -> bool:
    """Whether every list a many-valued path iterates is there and is a list."""
    parsed, values, gap = parse_path(path), [doc], False
    steps = [(None, parsed.filter)] if parsed.filter is not None else []
    steps += [(step, step.filter) for step in parsed.steps]
    for step, keep in steps:
        if step is not None and not step.every:
            if step.index is not None:
                found = [v[step.index] for v in values if isinstance(v, list) and step.index < len(v)]
            else:
                found = [v[step.name] for v in values if isinstance(v, dict) and step.name in v]
            gap, values = gap or len(found) < len(values), found
        if step is not None and step.every or keep is not None:
            if gap or not all(isinstance(v, list) for v in values):
                return False
            values = [item for v in values for item in v]
            if keep is not None:
                key, value = keep
                values = [item for item in values if isinstance(item, dict) and str(item.get(key)) == value]
    return True


def _usage(basis_: dict, doc: object) -> int | None:
    value = settlement_basis.usage_evidence(basis_, {"terminal": doc})
    per_unit = (basis_.get("amount") or {}).get("unit_micro")
    if value is None or not isinstance(per_unit, int) or per_unit <= 0:
        return None
    return settlement_basis.ceil_micro(value, per_unit) + int(basis_.get("submission_charge_micro") or 0)


def _settled(terms: dict, basis_: dict, hold: int, doc: object, raw: bytes, evidence: int | None) -> int:
    """Step 5: what a charged answer costs by its `settle` form. A usage meter may exceed the hold;
    missing evidence settles at the hold."""
    if "usage" in (terms.get("settle") or {}):
        used = _usage(basis_, doc if doc is not None else _last_line(raw))
        return hold if used is None else used
    for tier, micro in zip((terms.get("settle") or {}).get("tiers") or (), terms.get("tiers_micro") or ()):
        if holds(tier["when"], {"response": doc}):
            return micro
    return hold if evidence is None else evidence


def _figure(terms: dict, doc: object, headers, terminal: bool, submitted: int | None,
            archived: bool = False) -> int | None:
    """The provider's reported charge: read off this answer, or for an async task the one it
    reported on the submission, which is when the task was billed; a terminal answer's own figure
    is never read."""
    if terminal:
        return submitted if (terms.get("settle") or {}).get("reported") else None
    return reported(terms, doc, headers, archived=archived)


def charge(terms: dict, basis_: dict, hold: int, status: int, doc: object, *, raw: bytes = b"",
           headers=None, request_data: dict | None = None, terminal: bool = False,
           submitted: int | None = None, archived: bool = False) -> tuple[int | None, int]:
    """(observed, actual) for a 2xx answer, by the settlement order from step 2: `free_when`, a
    readable reported charge, then the outcome with `bill`, then the `settle` form. `observed` is
    what the answer itself said it cost: a free outcome with no settle evidence says 0, as a row in
    today's spelling records it. A `terminal` answer is an async task's, settled with what the
    provider reported on its `submitted` submission. An `archived` answer is an archive hit,
    which carries no provider header to report a charge."""
    request_values = request_data if request_data is not None else terms.get("request") or {}
    endpoint = {"provider": terms["provider"], **terms}
    request = plugins.Request(method=terms["method"],
                              **request_document(endpoint, request_values, defaults=False))
    answer = plugins.Answer(status=status, headers=dict(headers or {}), raw=raw, body=doc)
    bill = terms.get("bill") or {}
    free_when = bill.get("free_when")
    if free_when is not None and holds(free_when, {
            **request_document(endpoint, request_values, defaults=True), "response": doc}):
        return 0, 0
    if (figure := _figure(terms, doc, headers, terminal, submitted, archived)) is not None:
        return figure, figure
    evidence = _evidence(terms, hold, doc, request, answer)
    judged = outcomes.judge(endpoint, status, doc, request=request, answer=answer)
    rule = {"error": bill.get("error", "free"), "miss": bill.get("miss", "free")}.get(judged.state, "charged")
    if rule == "free":
        return (0 if evidence is None else evidence), 0
    if rule == "metered":
        used = _usage(basis_, doc if doc is not None else _last_line(raw)) or 0
        return used, used
    if rule != "charged":
        return evidence, min(amount(terms, rule) + _base(terms), hold)
    return evidence, _settled(terms, basis_, hold, doc, raw, evidence)


def terminal(terms: dict, basis_: dict, outcome: str, doc: object) -> int:
    """What an async v2 task settles at on its terminal answer: a `billed_failure` is charged by
    its `settle` form, a `success` goes through steps 2 to 5 with the terminal document. A reported
    settle is the figure the provider reported on the submission, as a row in today's spelling
    settles it."""
    hold = int(basis_.get("reserve_micro") or 0)
    raw = json.dumps(doc).encode() if doc is not None else b""
    submitted = basis_.get("submission_charge_micro")
    if outcome != "billed_failure":
        return charge(terms, basis_, hold, 200, doc, raw=raw, terminal=True, submitted=submitted)[1]
    if (figure := _figure(terms, doc, None, True, submitted)) is not None:
        return figure
    return _settled(terms, basis_, hold, doc, raw, _evidence(terms, hold, doc, None, None))


def persisted(basis_: dict, terms: dict | None) -> dict:
    """The basis an async task is stored with: a v2 row's terms ride along, so the worker settles
    the terminal answer by the rules and rates the call was resolved with."""
    return basis_ if terms is None else {**basis_, "terms": terms}


def settle_terminal(basis_: dict, outcome: str, doc: object) -> int:
    """Raw micro-USD an async task settles at on a `success` or `billed_failure` terminal answer."""
    if basis_.get("terms") is not None:
        return terminal(basis_["terms"], basis_, outcome, doc)
    return settlement_basis.settle(basis_, {"terminal": doc})


def _answer_path(path: str) -> str:
    """An answer path up to its first `*` or filter, relative to the answer, as the spool keeps it."""
    kept = []
    for part in relative(path).split("."):
        if part == "*" or "[" in part:
            if "[" in part and part.split("[", 1)[0]:
                kept.append(part.split("[", 1)[0])
            break
        kept.append(part)
    return ".".join(kept)


def evidence_paths(ep: dict) -> tuple[str, ...]:
    """What a spooled answer to a v2 row keeps: the top-level objects its usage meters read, then
    every other answer path its outcome and settle rules read."""
    settle = ep.get("settle") or {}
    usage = settle.get("usage") or {}
    roots = [_answer_path(t["path"]).split(".", 1)[0] for t in usage.get("terms") or ()] or \
        ([_answer_path(usage["path"]).split(".", 1)[0]] if usage.get("path") else [])
    paths = [rule[form]["path"] for rule, form in ((settle, "count"), (settle, "reported"))
             if form in rule and "path" in rule[form]]
    for rule in (ep.get("expect"), (ep.get("error") or {}).get("when"), (ep.get("miss") or {}).get("when"),
                 (ep.get("miss") or {}).get("ok_when"), (ep.get("bill") or {}).get("free_when"),
                 *(tier["when"] for tier in settle.get("tiers") or ())):
        if rule is not None:
            paths += [p for p in leaf_paths(rule) if p.startswith("response")]
    return tuple(dict.fromkeys(p for p in roots + [_answer_path(p) for p in paths] if p))
