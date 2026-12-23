"""The v2 spelling of an endpoint row: one outcome declaration and the cost split into `price`,
`provenance`, `reserve`, `settle` and `bill`. Absent keys take the meaning each model states."""

from __future__ import annotations

import re
from decimal import Decimal
from typing import Annotated, Literal

from pydantic import AfterValidator, Field, TypeAdapter, model_validator

from .base import CONFIDENCES, COST_SOURCES, COST_UNITS, Date, Model, Money, field
from .common import CeilingParam, Json, RowBase
from .paths import (AnswerOrRequestPredicate, Predicate, RequestPath, RequestPredicate, ResponsePath,
                    ResponsePredicate, parse_path, relative)

_PLUGIN = re.compile(r"[a-z][a-z0-9_]*\.[a-z_][a-z0-9_]*")


def _plugin(name: str) -> str:
    if not _PLUGIN.fullmatch(name):
        raise ValueError(f"{name!r}: a plugin is named <module>.<function>")
    return name


PluginName = Annotated[str, AfterValidator(_plugin)]


def _one_of(model: Model, keys: tuple[str, ...], *, at_most: bool = False) -> None:
    given = [k for k in keys if k in model.model_fields_set]
    if len(given) > 1 or (not at_most and not given):
        raise ValueError(f"exactly one of {', '.join(keys)}, got {', '.join(given) or 'none'}")


class TableRow(Model):
    when: list[RequestPredicate] = Field(min_length=1)
    value: Money
    times: RequestPath | None = None
    times_min: int | float | None = None


class Fallback(Model):
    value: Money
    note: str = Field(min_length=1)


class PriceDisplay(Model):
    unit: str
    grouped: bool = False
    round_up: bool = False
    variable: bool = False
    maximum: bool = False
    value: Money | None = None


class Price(Model):
    """Absent: unpriced, never billable on treg's key. `base` is a fixed amount every charged
    answer bills on top of its units, and the hold carries once."""

    value: Money | None = None
    base: Money | None = None
    table: list[TableRow] | None = Field(default=None, min_length=1)
    rates: dict[str, Money] | None = Field(default=None, min_length=1)
    fallback: Fallback | None = None
    per: int = Field(default=1, ge=1)
    round: Literal["up"] | None = None
    currency: Literal["USD", "CNY", "credit", "unit"] = "USD"
    unit: Literal[COST_UNITS] | None = None  # type: ignore[valid-type]
    display: PriceDisplay | None = None
    note: str | None = None

    @model_validator(mode="after")
    def _shape(self) -> Price:
        _one_of(self, ("value", "table", "rates"))
        if (self.table is None) != (self.fallback is None):
            raise ValueError("a table needs a fallback, and a fallback needs a table")
        if "value" in self.model_fields_set and self.value is None and not self.note:
            raise ValueError("an unknown price (value: null) needs a note saying why")
        if self.currency == "unit" and not self.unit:
            raise ValueError("currency: unit names its meter in unit")
        if self.base is not None and self.rates is not None:
            raise ValueError("price.base needs a unit price; price.rates has none")
        return self


class Provenance(Model):
    x_kind = "C"
    source: Literal[COST_SOURCES]  # type: ignore[valid-type]
    source_url: str | None = None
    checked: Date
    confidence: Literal[CONFIDENCES]  # type: ignore[valid-type]

    @model_validator(mode="after")
    def _url(self) -> Provenance:
        if self.source != "observed" and not self.source_url:
            raise ValueError("source_url is required unless source is observed")
        return self


class RowsDefault(Model):
    value: int = Field(ge=1)
    source: Literal["docs", "observed", "legacy"]


class Rows(Model):
    """`max` binds every tier; `platform_max`, when set, is the smaller bound treg's key serves."""

    param: RequestPath | None = None
    default: RowsDefault | None = None
    max: int = Field(ge=1)
    platform_max: int | None = Field(default=None, ge=1)

    @model_validator(mode="after")
    def _shape(self) -> Rows:
        if self.param is None and (self.default is None or self.default.source != "legacy"):
            raise ValueError("rows without param is only a frozen legacy hold (default.source: legacy)")
        if self.default is not None and self.default.value > self.max:
            raise ValueError("rows.default.value exceeds rows.max")
        if self.platform_max is not None:
            if self.param is None:
                raise ValueError("rows.platform_max needs a param to bound")
            if self.platform_max >= self.max:
                raise ValueError("rows.platform_max must be below rows.max; otherwise write max alone")
            if self.default is not None and self.default.value > self.platform_max:
                raise ValueError("rows.default.value exceeds rows.platform_max")
        return self


class Entities(Model):
    """`required: true`: treg's key refuses a request in which no entity can be counted, instead of
    holding one."""

    from_: RequestPath | list[RequestPath] = Field(alias="from")
    max: int = Field(default=10_000, ge=1)
    required: Literal[True] | None = None


class ReserveMoney(Model):
    """A hold the caller names in USD: a request parameter whose value is a spend cap the provider
    enforces, above 0 and at most `max`."""

    param: RequestPath
    max: Money

    @model_validator(mode="after")
    def _shape(self) -> ReserveMoney:
        if self.max <= 0:
            raise ValueError("reserve.money.max must be above 0")
        return self


class Reserve(Model):
    """Absent: one unit, the flat price or the matched table row."""

    rows: Rows | None = None
    entities: Entities | None = None
    plugin: PluginName | None = None
    money: ReserveMoney | None = None
    max: Money | None = None

    @model_validator(mode="after")
    def _shape(self) -> Reserve:
        _one_of(self, ("rows", "entities", "plugin", "money"))
        if (self.plugin is None) != (self.max is None):
            raise ValueError("reserve.plugin needs max beside it, and max belongs only to a plugin")
        return self


class Count(Model):
    path: ResponsePath


class Reported(Model):
    """`missing: 0` settles an answer whose figure is absent at 0; without it, an absent figure
    falls to the outcome rules and the hold. `ok_only` reads the figure on a 2xx alone: a 4xx is
    free even when the provider reports a charge for it."""

    path: ResponsePath | None = None
    header: str | None = Field(default=None, min_length=1)
    unit: str = Field(min_length=1)
    scale: int | float = 1
    missing: Literal[0] | None = None
    ok_only: Literal[True] | None = None

    @model_validator(mode="after")
    def _shape(self) -> Reported:
        _one_of(self, ("path", "header"))
        return self


def _meter(text: str) -> str:
    path = parse_path(text)
    if path.filter is not None or any(step.every for step in path.steps) or not path.steps:
        raise ValueError(f"{text!r}: a usage meter is one value under response: names, indexes and "
                         "[k=v] filters, no * and no filter on the root")
    return text


MeterPath = Annotated[ResponsePath, AfterValidator(_meter)]


class UsageTerm(Model):
    path: MeterPath
    rate: Money


class SubmissionCharge(Model):
    """What an async row's submission answer bills by itself, in the price's currency, when `path`
    holds a value: alone when no job starts, else on top of the finished job's meter."""

    path: MeterPath
    value: Money


class Usage(Model):
    """`missing: 0` reads an answer without the meter as 0 used, for a provider that leaves a zero
    meter out; without it, such an answer settles at the hold."""

    path: MeterPath | None = None
    terms: list[UsageTerm] | None = Field(default=None, min_length=1)
    unit: str = Field(min_length=1)
    missing: Literal[0] | None = None
    submission: SubmissionCharge | None = None

    @model_validator(mode="after")
    def _shape(self) -> Usage:
        _one_of(self, ("path", "terms"))
        if self.missing is not None and self.path is None:
            raise ValueError("usage.missing belongs beside usage.path")
        return self


class Tier(Model):
    """What a charged answer costs, in the price's currency, when `when` holds on it."""

    when: ResponsePredicate
    value: Money


class Settle(Model):
    """Absent: the hold. `count` beside `reported` bills the rows returned when the answer reports
    no charge. `tiers` bills the first tier that holds, else the hold. `worst_case`,
    beside a reported or usage settle, is the most one call can settle at, in the price's currency:
    the hold is never below it. `hold_within_units`, beside a count or plugin settle, bills the hold
    when the bill comes within that many units of it and the answer counts at least one unit."""

    count: Count | None = None
    reported: Reported | None = None
    usage: Usage | None = None
    plugin: PluginName | None = None
    tiers: list[Tier] | None = Field(default=None, min_length=1)
    worst_case: Money | None = None
    hold_within_units: int | None = Field(default=None, ge=1)

    @model_validator(mode="after")
    def _shape(self) -> Settle:
        counted = () if self.count is not None and self.reported is not None else ("count",)
        _one_of(self, (*counted, "reported", "usage", "plugin", "tiers"))
        if self.worst_case is not None and self.reported is None and self.usage is None:
            raise ValueError("settle.worst_case belongs beside settle.reported or settle.usage")
        if self.hold_within_units is not None and self.count is None and self.plugin is None:
            raise ValueError("settle.hold_within_units belongs beside settle.count or settle.plugin")
        return self


class Bill(Model):
    """Absent: a hit is charged, a miss and an error are free, and a call its caller cancels gives
    the hold back. `cancelled: charged` keeps it once the request was sent: a purchase the provider
    may have completed, whose retry comes back free. `miss: metered` charges a miss what the
    `settle.usage` meter reads, and nothing when the answer has no meter."""

    miss: Literal["free", "charged", "metered"] | Annotated[int, Field(ge=1)] = "free"
    error: Literal["free", "charged"] = "free"
    cancelled: Literal["charged"] | None = None
    free_when: AnswerOrRequestPredicate | None = None


class OutcomeRule(Model):
    when: ResponsePredicate | None = None
    plugin: PluginName | None = None
    means: str | None = None

    @model_validator(mode="after")
    def _shape(self) -> OutcomeRule:
        _one_of(self, ("when", "plugin"))
        return self


class PlatformCheck(Model):
    """A request check treg's key runs before any hold: the plugin reads the request and returns
    None to serve it, or the reason it is refused."""

    plugin: PluginName


ClientErrors = Annotated[list[Annotated[int, Field(ge=400, le=499)]], Field(min_length=1)]


class MissRule(Model):
    """`status` lists the 4xx answers that are a miss (narrowed by `when` or `plugin`); without
    `status`, `when` or `plugin` judges a 2xx. `ok_when` or `ok_plugin`, beside `status`, judges a
    2xx too, for a provider that answers one miss with a 404 and another with an empty 2xx."""

    status: ClientErrors | None = None
    when: ResponsePredicate | None = None
    plugin: PluginName | None = None
    ok_when: ResponsePredicate | None = None
    ok_plugin: PluginName | None = None
    means: str | None = None

    @model_validator(mode="after")
    def _shape(self) -> MissRule:
        _one_of(self, ("when", "plugin"), at_most=True)
        _one_of(self, ("ok_when", "ok_plugin"), at_most=True)
        if not {"status", "when", "plugin"} & self.model_fields_set:
            raise ValueError("a miss rule needs status, when or plugin")
        if (self.ok_when is not None or self.ok_plugin is not None) and self.status is None:
            raise ValueError("ok_when judges a 2xx beside status; without status, use when or plugin")
        return self


class NotFoundRule(Model):
    status: Annotated[list[Annotated[int, Field(ge=200, le=499)]], Field(min_length=1)]
    when: ResponsePredicate | None = None
    means: str | None = None

    @model_validator(mode="after")
    def _shape(self) -> NotFoundRule:
        if self.when is None and any(200 <= s < 300 for s in self.status):
            raise ValueError("not_found with a 2xx status needs a when, or every success ends the call")
        return self


class V2Row(RowBase):
    expect: ResponsePredicate | None = field(kind="P")
    error: OutcomeRule | None = field(kind="P")
    miss: MissRule | None = field(kind="P")
    not_found: NotFoundRule | None = field(kind="P")
    price: Price | None = field(kind="P")
    provenance: Provenance | None = field(kind="C")
    reserve: Reserve | None = field(kind="P")
    settle: Settle | None = field(kind="P")
    bill: Bill | None = field(kind="P")
    bills_miss: Literal[True] | None = None
    ceiling_param: CeilingParam | None = field(kind="P")
    platform_check: PlatformCheck | None = field(kind="A")
    platform_query: Literal["declared"] | None = field(kind="A")
    async_: dict[str, Json] | None = field(alias="async", kind="P")

    @model_validator(mode="after")
    def _cost(self) -> V2Row:
        priced = self.price is not None and (
            self.price.table is not None or self.price.rates is not None
            or (self.price.value is not None and self.price.value > 0))
        if priced and self.provenance is None:
            raise ValueError("a priced row needs provenance")
        unknown = self.price is not None and "value" in self.price.model_fields_set \
            and self.price.value is None
        if self.provenance is not None and (self.provenance.confidence == "unknown") != unknown:
            raise ValueError("provenance.confidence is unknown exactly when price.value is null")
        if self.bill is not None and self.bill.miss == "metered" \
                and (self.settle is None or self.settle.usage is None):
            raise ValueError("bill.miss: metered needs settle.usage, the meter a miss is charged by")
        if self.settle is not None and self.settle.tiers is not None:
            price = self.price
            if price is None or price.value is None or price.base is not None or price.per != 1 \
                    or self.reserve is not None or any(t.value > price.value for t in self.settle.tiers):
                raise ValueError("settle.tiers needs a flat price.value for one unit, which no tier exceeds")
        if self.price is not None and self.price.rates is not None:
            if self.reserve is None or self.reserve.plugin is None \
                    or (self.settle is not None and self.settle.plugin is None):
                raise ValueError("price.rates stands only beside plugins: a reserve.plugin, and a "
                                 "settle, if any, that is a plugin")
            if self.bill is not None and isinstance(self.bill.miss, int):
                raise ValueError("bill.miss in units needs a unit price; price.rates has none")
            if self.settle is not None and self.settle.hold_within_units is not None:
                raise ValueError("settle.hold_within_units needs a unit price; price.rates has none")
        return self


RESOLVED_KEYS = ("expect", "error", "miss", "not_found", "price", "provenance", "reserve", "settle",
                 "bill", "bills_miss", "ceiling_param")
_PREDICATE = TypeAdapter(Predicate)


def _plain(value: object) -> object:
    if value is None:
        return None
    if isinstance(value, Model):
        return value.model_dump(mode="json", by_alias=True, exclude_unset=True)
    if isinstance(value, bool):
        return value
    return _PREDICATE.dump_python(value, mode="json", exclude_unset=True)


def _number(text: str) -> int | float:
    value = Decimal(text)
    return int(value) if value == value.to_integral_value() else float(value)


def _legacy_location(path: str, input_schema: dict) -> str:
    """`query.x` in today's spelling: `pathParams.x` when the endpoint declares it a path parameter."""
    location, _, rest = path.partition(".")
    if location != "query":
        return path
    named = rest.split(".", 1)[0]
    return f"pathParams.{rest}" if named in (input_schema.get("pathParams") or {}) else f"queryParams.{rest}"


def _row_price(row: dict, input_schema: dict) -> dict:
    out = {"value": _number(row["value"])}
    if row.get("times"):
        out["times"] = _legacy_location(row["times"], input_schema)
    if row.get("times_min") is not None:
        out["times_min"] = row["times_min"]
    return out


def floor_rows(price: dict | None, input_schema: dict) -> dict | None:
    """A price table's rows without their conditions, in today's display shape: what the served
    floor (`table_min`) is read from, whether or not that shape can show the conditions."""
    table = (price or {}).get("table")
    return None if table is None else {"table": [_row_price(row, input_schema) for row in table]}


def _table_view(table: list[dict], input_schema: dict) -> list[dict] | None:
    """A price table in today's display shape (`when` as a map of request fields to values), or
    None when a row has a condition other than one equality, which today's shape cannot show."""
    rows = []
    for row in table:
        if any(not isinstance(c, dict) or c.get("op") != "equals" for c in row["when"]):
            return None
        rows.append({"when": {_legacy_location(c["path"], input_schema): c["value"] for c in row["when"]},
                     **_row_price(row, input_schema)})
    return rows


def cost_type(price: dict | None, reserve: dict | None, settle: dict | None, bill: dict) -> str | None:
    """Today's `cost.type` label of a v2 row, for the views that show one: free, per_result (the
    bill follows a quantity), per_call (a miss is charged) or per_success. A call-priced row whose
    settle is a plugin is per_success: the plugin bills what each answer returned."""
    if price is None:
        return None
    if price.get("value") is not None and Decimal(price["value"]) == 0:
        return "free"
    call = price.get("unit") == "call"
    if call and "plugin" in (settle or {}):
        return "per_success"
    reported_call = call and "plugin" in (reserve or {}) and "reported" in (settle or {})
    if not reported_call and (reserve is not None or (settle or {}).keys() & {"count", "plugin"}):
        return "per_result"
    if bill.get("miss") == "charged":
        return "per_call"
    return "per_success"


def _reserve_view(reserve: dict, input_schema: dict) -> dict:
    if "rows" in reserve:
        rows = reserve["rows"]
        view = {"param": _legacy_location(rows["param"], input_schema)} if rows.get("param") else {}
        return {"rows": {**view, **{k: rows[k] for k in ("default", "max", "platform_max") if k in rows}}}
    return {"entities": {}} if "entities" in reserve else {}


def served_cost(row: dict, input_schema: dict) -> dict | None:
    """The served cost of a v2 row: its price, provenance, hold and settle forms in today's `cost`
    shape, so every view and eligibility check that reads `cost` reads a v2 row unchanged. Billing
    never reads it."""
    price, provenance = row.get("price"), row.get("provenance") or {}
    if price is None:
        return None
    reserve, settle = row.get("reserve") or {}, row.get("settle") or {}
    out: dict = {"type": cost_type(price, row.get("reserve"), row.get("settle"), row["bill"])}
    if price.get("value") is not None:
        out["value"] = _number(price["value"])
    if price.get("base") is not None:
        out["call_fee"] = _number(price["base"])
    if price.get("rates") is not None:
        out["fallback"] = {"value": _number(reserve["max"]),
                           "note": "the most one call is held at; its plugin's quantities are priced by the rates"}
        display = price.get("display") or {}
        if display.get("value") is not None and not display.get("maximum"):
            out["value"] = _number(display["value"])
    if price.get("table") is not None:
        if (table := _table_view(price["table"], input_schema)) is not None:
            out["table"] = table
        out["fallback"] = {"value": _number(price["fallback"]["value"]), "note": price["fallback"]["note"]}
    for key in ("currency", "per", "unit"):
        if key in price:
            out[key] = price[key]
    if "display" in price:
        out["display"] = {k: (_number(v) if k == "value" else v) for k, v in price["display"].items()}
    if view := _reserve_view(reserve, input_schema):
        out["reserve"] = view
    if "count" in settle:
        out["settle"] = {"count": {"path": relative(settle["count"]["path"])}}
    reported = settle.get("reported") or {}
    if reported.get("path"):
        out["reported_charge"] = {"path": relative(reported["path"]), "unit": reported["unit"]}
    usage = settle.get("usage")
    if usage is not None:
        out["settle"] = "usage"
        out["usage"] = {"unit": usage["unit"], **(
            {"terms": [{"path": relative(t["path"]), "rate": float(t["rate"])} for t in usage["terms"]]}
            if "terms" in usage else {"path": relative(usage["path"])})}
    if settle.get("worst_case") is not None:
        out["worst_case"] = _number(settle["worst_case"])
    out.update(provenance)
    if "note" in price:
        out["note"] = price["note"]
    if row.get("bills_miss") is True:
        out["bills_miss"] = True
    return out


def served(row: V2Row, input_schema: dict) -> dict:
    """The v2 keys of a resolved row as plain JSON values: every key present, absence as its stated
    meaning (None, or the default `bill`), money as quoted decimal strings, predicates as written;
    and `cost`, the served cost view's source."""
    out = {key: _plain(getattr(row, key)) for key in RESOLVED_KEYS}
    if out["bills_miss"] is None:  # a row that does not declare it is served as before the key existed
        del out["bills_miss"]
    bill = row.bill or Bill()
    out["bill"] = {"miss": bill.miss, "error": bill.error,
                   **({"cancelled": bill.cancelled} if bill.cancelled is not None else {}),
                   **({"free_when": _plain(bill.free_when)} if bill.free_when is not None else {})}
    return {**out, "cost": served_cost(out, input_schema)}


def is_v2(endpoint: dict) -> bool:
    return "bill" in endpoint
