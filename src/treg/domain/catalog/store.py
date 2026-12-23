"""Reader for the endpoint catalog (`src/treg/catalog/*.yaml`) — the operations layer.

The marketplace registry (`oauth_providers.py`) catalogs CREDENTIALS: how to connect a provider.
This reads the other half: what you can DO once connected — which endpoints exist per platform,
what they cost, and which ones were actually verified against the live API. See
`docs/context/architecture/catalog.md` for the data's schema and curation process.

SERVER-SIDE ONLY. The CLI must never import this (it pulls in pyyaml, which is a `[server]` extra);
`treg catalog` is a thin client over the /catalog/* endpoints like every other CLI command.

The data is read-only and changes only on deploy, so it is parsed once and cached in the process.
Every endpoint file is read through the strict models of `schema`: a file or row they reject, or a
duplicate id, fails the load (CI validates the same models first). A missing catalog dir is empty.
"""

from __future__ import annotations

import json
import math
import re
import shlex
from bisect import bisect_right
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

from . import params, schema
from .schema import CONFIDENCES, COST_SOURCES, COST_UNITS  # noqa: F401 - re-exported vocabulary

# The YAML data ships at the package root (`src/treg/catalog/`), not next to this module.
CATALOG_DIR = Path(__file__).resolve().parents[2] / "catalog"
EXAMPLES_DIRNAME = "examples"
EXAMPLE_MAX_BYTES = 10_000
CAPABILITIES_FILE = "capabilities.yaml"
FX_FILE = "fx.yaml"
ALIASES_FILE = "aliases.yaml"
CONTRACTS_FILE = "contracts.yaml"   # capability contracts (routing)
ADAPTERS_FILE = "adapters.yaml"     # per-endpoint adapters (routing)
ID_ALIASES_FILE = "id_aliases.yaml"  # another id a tool answers to -> its id

# What an endpoint IS, so the marketplace can browse the useful surface and tuck the plumbing away:
#   data    — fetch/scrape/enrich a resource (the DEFAULT when `kind:` is absent).
#   action  — a meaningful WRITE on the connected user's own account (post, reply, update a budget).
#   account — the provider's own bookkeeping CRUD (create/delete a lead-list, manage webhooks).
#   utility — helpers with no data of their own (token generators, enum/location lookups, decrypt).
# `data`+`action` are the browse surface; `account`+`utility` are "management endpoints" — served in
# the endpoint list with `kind` set, but kept OUT of the census counts and the default platform view.
#   routed  — a GENERATED first-party endpoint (`treg.<capability>`) that picks among the children
#             of one capability (domain/catalog/routing); never hand-written.
KINDS = ("data", "action", "account", "utility", "routed")
DEFAULT_KIND = "data"
HIDDEN_KINDS = frozenset({"account", "utility"})  # served, but never inflate the browse counts


def browsable(ep: dict) -> bool:
    """An endpoint the PUBLIC pages may count or list: hidden utility kinds out, and the
    `kind: routed` meta-rows (PR #242) out with them - a routed row delegates to children that
    are already on the page, so anywhere public it double-counts and surfaces a provider named
    "treg", which the brand rules say must never appear as a vendor."""
    return ep["kind"] not in HIDDEN_KINDS and ep.get("kind") != "routed"

def _no_cache_providers() -> frozenset[str]:
    from ...config import get_settings
    return get_settings().no_cache_providers_set


def paused_providers() -> frozenset[str]:
    from ...config import get_settings
    return get_settings().paused_providers_set


def paused(ep: dict) -> bool:
    """The endpoint's provider is paused on this deployment (TREG_PAUSED_PROVIDERS): out of every
    search and find answer, while `by_id` keeps it so a direct lookup can say why."""
    return ep.get("provider", "") in paused_providers()


# A platform key spends OUR money on a caller's behalf, so it is allowed only where the price is
# machine-computable and provenanced. `account`-kind routes are the provider's own bookkeeping —
# never worth spending on — and `own_account` scope needs the caller's own credential by definition.
PLATFORM_INELIGIBLE_KINDS = frozenset({"account"})


class EndpointIndex(dict):
    """A map keyed by endpoint id (`by_id`, `adapters`). A lookup also finds an entry by any alias of
    its id; iterating yields each entry once, under its own id. The id to record, price or limit by
    is the row's `id`, never the text that found it."""

    def __init__(self, rows: dict[str, dict], aliases: dict[str, str]):
        super().__init__(rows)
        self._aliases = aliases

    def __missing__(self, key: str) -> dict:
        return super().__getitem__(self._aliases[key])

    def __contains__(self, key: object) -> bool:
        return super().__contains__(key) or super().__contains__(self._aliases.get(key))

    def get(self, key, default=None):
        row = super().get(key)
        return row if row is not None else super().get(self._aliases.get(key), default)


def _by_capability(endpoints: Iterable[dict], adapters: dict) -> dict[str, list[dict]]:
    """capability -> the rows that serve it, in catalog order: a row's own capability, and any other
    its adapter was verified for."""
    serving: dict[str, list[dict]] = {}
    for e in endpoints:
        adapter = adapters.get(e["id"])
        for capability in {e["capability"], *(adapter.verified_capabilities if adapter else ())}:
            if capability:
                serving.setdefault(capability, []).append(e)
    return serving


@dataclass(frozen=True)
class Catalog:
    fx: dict[str, float] = field(default_factory=dict)           # currency -> USD rate (fx.yaml)
    # provider service -> USD per credit, or None when the provider publishes no per-credit price.
    # Credits are PROVIDER-scoped, never a currency: one scrapecreators credit and one lusha credit
    # are unrelated, so this cannot live in `fx` alongside CNY.
    credit_rates: dict[str, float | None] = field(default_factory=dict)
    # service -> meter -> the day its rate was confirmed; the meter of a credit is "".
    rates_checked: dict[str, dict[str, str]] = field(default_factory=dict)
    # service -> {"usd", "fee_usd_month"} for rates TREG SET (fx.yaml `kind: treg_shared_plan`).
    # Kept separately because two consumers need the distinction: the reconcile recovery report
    # computes fee-vs-collected from it, and any surface explaining provenance must say whose price
    # this is. The rate itself still lives in `credit_rates` like any other — pricing machinery
    # neither knows nor cares that the rate is ours.
    shared_plans: dict[str, dict] = field(default_factory=dict)
    # service -> paid calls/team/day for rates treg set to ZERO (fx.yaml `kind: treg_trial`): a
    # capped free taste served on treg's own free-tier key. Endpoints whose catalog cost is `free`
    # do not consume it. The allowance lives beside the zero because at $0 the price gives no brake
    # — the cap is the only per-team congestion control, so an entry without one is invalid
    # (check_fx). application.call.trial.take_place reads this.
    trial_pools: dict[str, int] = field(default_factory=dict)
    # provider service -> meter name -> USD per one unit of that meter (fx.yaml `unit_rates_usd`).
    # Providers that bill in a proprietary meter (Semrush API units, Majestic's three pools, Moz's
    # row quota) get one rate per meter — a provider can have several, and they do not convert
    # into each other any more than two providers' credits do.
    unit_rates: dict[str, dict[str, float | None]] = field(default_factory=dict)
    platforms: dict[str, dict] = field(default_factory=dict)     # slug -> {label, category}
    capabilities: dict[str, str] = field(default_factory=dict)   # id -> description
    # id -> a short title for people, where the description (written for agents too) runs long
    capability_titles: dict[str, str] = field(default_factory=dict)
    capability_people_data: dict[str, bool] = field(default_factory=dict)
    endpoints: list[dict] = field(default_factory=list)          # normalized endpoint dicts
    # query word -> catalog words that mean the same thing (aliases.yaml) — search-time only
    aliases: dict[str, list[str]] = field(default_factory=dict)
    # lazy per-instance search index (see _search_fields) — never part of identity or repr
    _search_fields: list | None = field(default=None, init=False, repr=False, compare=False)
    _compared: dict | None = field(default=None, init=False, repr=False, compare=False)  # see compared()
    _search_text: list | None = field(default=None, init=False, repr=False, compare=False)  # see _search_text()
    # lazy per-instance find index (see find_recall.index) — same pattern as _search_fields
    _find_index: object | None = field(default=None, init=False, repr=False, compare=False)
    _provider_phrases: list | None = field(default=None, init=False, repr=False, compare=False)  # see provider_phrases()
    _provider_focus: dict | None = field(default=None, init=False, repr=False, compare=False)  # see _reaches()
    _platform_accounts: dict | None = field(default=None, init=False, repr=False, compare=False)  # see platform_accounts()
    _retention_forbidden: frozenset | None = field(default=None, init=False, repr=False, compare=False)  # see retention_forbidden()
    _async_references: dict | None = field(default=None, init=False, repr=False, compare=False)  # see async_references()
    _capability_rows: dict | None = field(default=None, init=False, repr=False, compare=False)  # see for_capability()
    by_id: dict[str, dict] = field(default_factory=dict)
    provider_meta: dict[str, dict] = field(default_factory=dict)  # service -> {limits, pricing_url, docs}
    # service -> {in, name, unit}: a caller ceiling forwarded as an upstream query param.
    # Kept off provider_meta so catalog reads do not grow a new public field.
    ceiling_params: dict[str, dict] = field(default_factory=dict)
    client_headers: dict[str, str] = field(default_factory=dict)
    partner_headers: dict[str, str] = field(default_factory=dict)
    contracts: dict = field(default_factory=dict)   # capability -> routing.Contract
    adapters: dict = field(default_factory=dict)    # endpoint id -> routing.Adapter (verified flag set)
    id_aliases: dict[str, str] = field(default_factory=dict)  # another id a tool answers to -> its id

    def id_of(self, recorded: str) -> str:
        """The tool's id today, for an id a stored row was written with before a rename."""
        return self.id_aliases.get(recorded, recorded)

    def recorded_as(self, endpoint_ids: Iterable[str]) -> list[str]:
        """Every id rows of these tools may be stored under: their ids and all their aliases."""
        ids = set(endpoint_ids)
        return [*ids, *(alias for alias, endpoint_id in self.id_aliases.items() if endpoint_id in ids)]

    def kinds_recorded_as(self, kind: str) -> list[str]:
        """Every kind rows of this resource kind may be stored under: a job kind (`poll:<id>`,
        `fetch:<id>`) names a tool, so it is also stored under that tool's former ids."""
        verb, _, endpoint_id = kind.partition(":")
        if verb not in ("poll", "fetch") or not endpoint_id:
            return [kind]
        return [f"{verb}:{each}" for each in self.recorded_as([self.id_of(endpoint_id)])]

    def for_capability(self, capability: str) -> list[dict]:
        if self._capability_rows is None:
            object.__setattr__(self, "_capability_rows", _by_capability(self.endpoints, self.adapters))
        return list(self._capability_rows.get(capability, ()))

    def for_platform(self, slug: str) -> list[dict]:
        return [e for e in self.endpoints if e["platform"] == slug]

    def for_provider(self, service: str) -> list[dict]:
        return [e for e in self.endpoints if e["provider"] == service]

    def retention_forbidden(self, service: str | None) -> bool:
        """True when every row of the provider says `response_retention: forbidden`: no answer of
        that provider may be kept, whichever of its routes a call reaches, catalog row or not."""
        if self._retention_forbidden is None:
            rows: dict[str, list[bool]] = {}
            for e in self.by_id.values():
                rows.setdefault(e["provider"], []).append(e.get("response_retention") == "forbidden")
            object.__setattr__(self, "_retention_forbidden",
                               frozenset(p for p, flags in rows.items() if all(flags)))
        return bool(service) and service in self._retention_forbidden

    def platform_accounts(self) -> dict[str, frozenset[str]]:
        """provider -> the treg accounts its rows name (`platform_account`). A provider listed here
        issues one key per product: each of its rows is served by the one account it names, or by
        the primary when it names none, and never by a pooled key."""
        if self._platform_accounts is None:
            named: dict[str, set[str]] = {}
            # by_id, not endpoints: a retired or broken row still says its provider never pools.
            for e in self.by_id.values():
                if e.get("platform_account"):
                    named.setdefault(e["provider"], set()).add(e["platform_account"])
            object.__setattr__(self, "_platform_accounts", {k: frozenset(v) for k, v in named.items()})
        return self._platform_accounts

    def async_references(self, provider: str | None, endpoint_id: str | None) -> list[tuple[str, dict]]:
        """How the provider's async descriptors name this tool: ("poll" | "fetch", the parameter that
        carries the job's id) for each, in catalog order. Empty when no job is read through it."""
        if self._async_references is None:
            found: dict[tuple, list[tuple[str, dict]]] = {}
            for e in self.endpoints:
                descriptor = e.get("async") or {}
                poll, result = descriptor.get("poll") or {}, descriptor.get("result") or {}
                for kind, target, param in (("poll", poll.get("endpoint"), poll.get("param")),
                                            ("fetch", result.get("fetch"), result.get("fetch_param"))):
                    if target and isinstance(param, dict):
                        found.setdefault((e.get("provider"), target), []).append((kind, param))
            object.__setattr__(self, "_async_references", found)
        return list(self._async_references.get((provider, endpoint_id), ()))

    def compared(self) -> dict[tuple[str, str], frozenset[str]]:
        """The capabilities worth a comparison, (platform, capability) -> its providers: at least two
        providers serve it on that platform, browsable endpoints only. The one rule behind a shelf's
        comparison cards, the comparison pages and their sitemap entries, and a provider's
        "compare" links."""
        if self._compared is None:
            sellers: dict[tuple[str, str], set[str]] = {}
            for e in self.endpoints:
                if e.get("capability") and browsable(e):
                    sellers.setdefault((e["platform"], e["capability"]), set()).add(e["provider"])
            object.__setattr__(self, "_compared", {k: frozenset(v) for k, v in sellers.items() if len(v) >= 2})
        return self._compared


    def cost_view(self, cost, provider: str | None = None) -> dict | None:
        """A cost dict with a computed `usd` field — USD for ONE chargeable event (one call, or one
        result, per `cost.type`). Source of truth stays in the provider's BILLING currency; USD is
        derived at serve time from fx.yaml so a rate refresh re-prices the whole catalog at once.
        `usd` is None when the value or the rate is unknown — never 0, because "we don't know" and
        "it's free" are different answers and only one of them may be billed against.

        Three kinds of denomination convert, and they convert differently:
          - a real currency (USD, CNY) via fx.yaml `rates_to_usd`, keyed by currency;
          - `currency: credit` — NOT a currency but a PROVIDER-scoped unit (one scrapecreators
            credit and one lusha credit are unrelated), via `credit_rates_usd`, keyed by service;
          - `currency: unit` — the provider's own meter, via `unit_rates_usd[provider][unit]`.
        Hence `provider`. A null rate keeps `usd` None and the client displays the native amount.

        `per` (default 1) is the quantity the price covers, so a $2.00-per-1,000-rows endpoint
        records `value: 2.0, per: 1000, unit: row` and prices out at $0.002 per row."""
        if not isinstance(cost, dict):
            return None
        # A table's explicit fallback is its validated global upper bound.  It is therefore the
        # one safe scalar to expose to eligibility and callers that cannot render the matrix.
        fallback = cost.get("fallback") if isinstance(cost.get("fallback"), dict) else {}
        value = cost.get("value", fallback.get("value"))
        cur = cost.get("currency", "USD")
        per = cost.get("per") or 1
        if cur == "credit":
            rate = self.credit_rates.get(provider)
        elif cur == "unit":
            rate = self.unit_rates.get(provider or "", {}).get(str(cost.get("unit") or ""))
        else:
            rate = self.fx.get(cur)
        # 9 decimals, not 6: a per-row price can be a ten-thousandth of a cent and rounding it to
        # zero would turn a real charge into "free" for anything reading `usd` as money.
        usd = (round(value * rate / per, 9)
               if isinstance(value, (int, float)) and rate is not None and per > 0 else None)
        out = {**cost, "usd": usd}
        meter = str(cost.get("unit")) if cur == "unit" else "" if cur == "credit" else None
        rate_checked = self.rates_checked.get(provider or "", {}).get(meter)
        if usd and rate_checked and cost.get("checked"):
            out["checked"] = max(str(cost["checked"]), rate_checked)
        # Optional presentation metadata describes the charge unit without changing billing.
        display = cost.get("display") or {}
        if usd is not None and display:
            grouped = display.get("grouped", False)
            out["display_usd"] = round(usd * per, 9) if grouped else usd
            if isinstance(display.get("value"), (int, float)):
                # The price of one `unit` when it is not the reserve unit: a job held at its
                # 500-page maximum but billed per page shows the page price. Billing reads `usd`.
                out["display_usd"] = round(display["value"] * rate, 9)
            unit = display["unit"]
            if grouped and per == 1_000_000:
                out["display_unit"] = f"1M {unit}"
            else:
                out["display_unit"] = f"{per:g} {unit}" if grouped else unit
            if display.get("round_up"):
                out["display_unit"] = "started " + out["display_unit"]
            out["display_suffix"] = "+" if display.get("variable") else ""
            out["display_prefix"] = "up to " if display.get("maximum") else ""
        # A table prices out as a RANGE: `usd` stays the validated ceiling (what reserve and
        # eligibility read), `usd_min` is the cheapest row so a display never shows only the
        # worst case as "the price" (an H3 video is $0.25 typical against a $1.96 ceiling).
        floor = cost.get("table_min")
        if isinstance(floor, (int, float)) and rate is not None and per > 0 and usd is not None:
            out["usd_min"] = min(usd, round(floor * rate / per, 9))
        # `usd_default` is what the table holds for a call that takes every declared default, the
        # figure a table is quoted at (`advertised_usd`); reserve and eligibility still read `usd`.
        quoted = cost.get("table_default")
        if isinstance(quoted, (int, float)) and rate is not None and per > 0 and usd is not None:
            out["usd_default"] = round(quoted * rate / per, 9)
        # A meter-priced table is advertised as a unit rate; `usd`/`usd_min` stay the reserve
        # ceiling and floor for a whole call.
        span = cost.get("table_rate")
        rate_unit = cost.get("table_rate_unit")
        if isinstance(span, list) and len(span) == 2 and isinstance(rate_unit, str) \
                and rate_unit and rate is not None and per > 0 \
                and usd is not None:
            out["rate_usd_min"] = round(float(span[0]) * rate / per, 9)
            out["rate_usd"] = round(float(span[1]) * rate / per, 9)
            out["rate_unit"] = rate_unit
        # A $0 trial price travels with its allowance, so every surface showing the price can also
        # say how much of it a team gets — a bare $0.00 would read as unlimited.
        if provider in self.trial_pools and usd == 0:
            out["trial_calls_per_team_day"] = self.trial_pools[provider]
        return out

    def advertised_usd(self, cost: dict | None) -> float | None:
        """Dollar figure catalog_search / catalog_get should quote for one typical paid call.

        `usd` is the reserve unit: for `per` > 1 it is the linear slice (Hunter Domain Search
        → $0.00245/email). When `display.grouped` is set, `display_usd` is the chargeable
        event — one search credit, one started block — which is what a live successful call
        actually bills and what `usd_per_call` must say. A price table without a `display` is
        quoted at `usd_default`, its hold for a call that takes every declared default, not at its
        ceiling. Settlement still reads `usd`.
        """
        if not cost or cost.get("varies"):
            return None  # a routed row whose children bill misses: the note carries the range
        for key in ("display_usd", "usd_default", "usd"):
            value = cost.get(key)
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                return value
        return None

    def platform_eligible(self, endpoint: dict) -> bool:
        """May treg serve this endpoint with a PLATFORM key, billed to the caller's balance?

        One predicate, so the API, the validator and the proxy cannot drift apart. A missing or
        unknown price must read as "refuse", never as free (docs/context/architecture/catalog.md,
        Cost). Three things must hold: the USD cost is computable, the price provenance is at least
        `documented` (a provider-published rate is billable - `verified` remains
        the gold standard the drift reports police; `inferred`/`unknown` stay refused), and the
        route is not the caller's own account's business (`own_account` scope / `account` kind).
        The live-verified stamp is deliberately NOT required anymore: a broken route fails
        unbilled under per_success/per_result, and the fail-closed daily cap bounds the rest —
        coverage beats caution now that the ladder and settle logic are proven.
        """
        # A marked row is retained only to explain a cached id and point at its replacement. It is
        # never an offer treg may spend against, even if its historical price remains complete.
        if endpoint.get("status"):
            return False
        if endpoint.get("kind") == "routed":
            return bool(endpoint.get("routed_children"))
        # Blocked on treg's own plan: the route works, the price is real, and the shared key
        # still cannot serve it — a documented upstream "your subscription does not include this
        # endpoint". Discovery keeps the row (a caller's own key may serve it); the offer doesn't.
        if endpoint.get("platform_blocked"):
            return False
        cost = self.cost_view(endpoint.get("cost"), endpoint.get("provider"))
        if not cost or cost.get("usd") is None:
            return False
        # A FREE route needs no price provenance: `confidence` says how much we trust a NUMBER we
        # are about to charge, and there is no number here.
        priced_or_free = (cost.get("type") == "free" and not cost.get("usd")) \
            or cost.get("confidence") in ("verified", "documented")
        kind = endpoint.get("kind") or DEFAULT_KIND
        managed = isinstance(endpoint.get("managed_resource"), dict)
        return bool(priced_or_free
                    and endpoint.get("scope") != "own_account"
                    and (kind not in PLATFORM_INELIGIBLE_KINDS or managed))


_CACHE: Catalog | None = None

def capability_key(platform: str, capability: str) -> str:
    """A capability's URL segment on a platform: its id without the platform's prefix (`enrich` for
    `companies.enrich` on companies), or the whole id when it is filed under another prefix."""
    return capability.removeprefix(platform + ".")


def compared_capability(cat: Catalog, platform: str, key: str) -> str | None:
    """The compared capability a URL segment names on a platform, or None when there is none."""
    compared = cat.compared()
    return next((c for c in (f"{platform}.{key}", key) if (platform, c) in compared), None)


def load(*, refresh: bool = False, directory: Path | None = None) -> Catalog:
    """The parsed catalog, cached for the life of the process. `refresh`/`directory` exist for tests."""
    global _CACHE
    if directory is not None:
        return _parse(Path(directory))
    if _CACHE is None or refresh:
        _CACHE = _parse(CATALOG_DIR)
    return _CACHE


def _core_first(path: Path) -> tuple[str, bool]:
    name = path.name.removesuffix(".yaml")
    return (name.removesuffix(".extended"), name.endswith(".extended"))


def _read_yaml(path: Path) -> dict:
    """A shared catalog file (taxonomy, rates, aliases, routing): absent reads as empty, unparsable
    fails the load."""
    if not path.is_file():
        return {}
    data = schema.read_yaml(path)
    return data if isinstance(data, dict) else {}


def _with_query_params(input_schema: object, shared: dict) -> dict:
    """`input` with the provider's shared query parameters added under names it does not declare.
    Accepts the flat `{name: spec}` form and the `{properties: {...}}` form an endpoint may use."""
    inp = dict(input_schema) if isinstance(input_schema, dict) else {}
    own = inp.get("queryParams")
    if isinstance(own, dict) and isinstance(own.get("properties"), dict):
        inp["queryParams"] = {**own, "properties": {**shared, **own["properties"]}}
    else:
        inp["queryParams"] = {**shared, **(own if isinstance(own, dict) else {})}
    return inp


def effective_async_descriptor(default: object, override: object = None) -> object:
    """The descriptor an endpoint actually follows: its own block, else the provider file's default.

    An endpoint block REPLACES the provider default wholesale - a descriptor is one protocol, and
    a protocol that differs in one axis (MiniMax v2 versus v1) differs in its poll target, status
    vocabulary and result location together, so a field-wise merge only ever produced descriptors
    nobody had written down. ``false`` is the explicit opt-out for utility and synchronous rows
    sharing a file with async submissions; absence means inherit. Non-mapping values pass through
    for the validator to reject."""
    if override is False:
        return None
    if override is None:
        return default
    return override


def _table_floor(cost: object, input_schema: object) -> float | None:
    """The cheapest price a `cost.table` can produce, in the table's own currency: the smallest
    row value, a `times` row taken at its field's declared minimum (or 1). Display only - reserve
    and settle read the rows themselves."""
    if not isinstance(cost, dict) or not isinstance(cost.get("table"), list):
        return None
    fields: dict[str, dict] = {}

    def add(items: dict, prefix: str) -> None:  # nested objects (Replicate `input.*`) included
        for name, spec in items.items():
            if isinstance(spec, dict):
                fields[f"{prefix}.{name}"] = spec
                if isinstance(spec.get("properties"), dict):
                    add(spec["properties"], f"{prefix}.{name}")

    if isinstance(input_schema, dict):
        for location in ("pathParams", "queryParams", "body"):
            block = input_schema.get(location)
            if isinstance(block, dict) and isinstance(block.get("properties"), dict):
                block = block["properties"]
            if isinstance(block, dict):
                add(block, location)
    floors = []
    for row in cost["table"]:
        if not isinstance(row, dict) or not isinstance(row.get("value"), (int, float)):
            continue
        value = float(row["value"])
        if isinstance(row.get("times"), str):
            spec = fields.get(row["times"], {})
            low = row.get("times_min", spec.get("minItems" if spec.get("type") == "array" else "min"))
            value *= float(low) if isinstance(low, (int, float)) and low > 0 else 1.0
        floors.append(value)
    return min(floors) if floors else None


def _table_rate(cost: object) -> tuple[float, float, str] | None:
    """Rate span for tables whose rows multiply one recognized request meter."""
    if not isinstance(cost, dict) or not isinstance(cost.get("table"), list) or not cost["table"]:
        return None
    values = []
    meter: str | None = None
    for row in cost["table"]:
        if not isinstance(row, dict) or not isinstance(row.get("value"), (int, float)):
            return None
        times = row.get("times")
        if times is None and any(str(f).rsplit(".", 1)[-1] == "duration" for f in row.get("when") or {}):
            # A flat row pinning the duration itself (`duration: -1`, the provider's auto mode)
            # is a whole-clip reserve ceiling, not a rate; the per-second rows still quote the model.
            continue
        if not isinstance(times, str):
            return None
        unit = {"duration": "s", "max_steps": "step"}.get(times.rsplit(".", 1)[-1])
        if unit is None or (meter is not None and meter != unit):
            return None
        meter = unit
        values.append(float(row["value"]))
    if not values or meter is None:
        return None
    return (min(values), max(values), meter)


_ABSENT = object()


def _defaults(block: object, sample: object) -> dict:
    """One input block's fields as a default call sends them: each field's declared `default`, a
    required field's `test_request` value, else the one value its enum admits; nested objects
    likewise. Other fields are left out."""
    out: dict = {}
    for name, spec in (block.items() if isinstance(block, dict) else ()):
        if not isinstance(spec, dict):
            continue
        given = sample.get(name, _ABSENT) if isinstance(sample, dict) else _ABSENT
        enum = spec.get("enum")
        value = (spec["default"] if "default" in spec
                 else given if spec.get("required") and given is not _ABSENT
                 else enum[0] if spec.get("required") and isinstance(enum, list) and len(enum) == 1
                 else _ABSENT)
        nested = spec.get("properties")
        if isinstance(nested, dict) and (value is _ABSENT or isinstance(value, dict)):
            inner = _defaults(nested, given)
            if inner or value is not _ABSENT:
                value = {**(value if isinstance(value, dict) else {}), **inner}
        if value is not _ABSENT:
            out[name] = value
    return out


def default_request(ep: dict) -> dict:
    """The request a call that takes every declared default sends (`_defaults`), in the
    `queryParams` / `pathParams` / `body` shape the hold prices."""
    sample = ep.get("test_request") if isinstance(ep.get("test_request"), dict) else {}
    out = {}
    for location in ("queryParams", "pathParams", "body"):
        block = (ep.get("input") or {}).get(location)
        if isinstance(block, dict) and isinstance(block.get("properties"), dict):
            block = block["properties"]
        out[location] = _defaults(block, sample.get(location))
    return out


def _no_table_price(ep: dict, request: dict) -> None:
    return None


_table_price: Callable[[dict, dict], object] = _no_table_price


def configure_table_price(price: Callable[[dict, dict], object]) -> None:
    """Composition seam (`bootstrap`): what a price table holds for a request, in the table's own
    currency per `per` units, read from the call runtime's pricer, which this domain does not
    import. The catalog quotes each table at its default request (`table_default`); unconfigured,
    a table is quoted at its ceiling. A catalog loaded before this is loaded again."""
    global _table_price, _CACHE
    if price is not _table_price:
        _table_price, _CACHE = price, None


def _table_default(ep: dict) -> float | None:
    table = (ep.get("price") or {}).get("table") if schema.v2.is_v2(ep) else (ep.get("cost") or {}).get("table")
    if not isinstance(table, list):
        return None
    value = _table_price(ep, default_request(ep))
    return None if value is None else float(value)


def _parse(directory: Path) -> Catalog:
    if not directory.is_dir():
        return Catalog()
    taxonomy = _read_yaml(directory / CAPABILITIES_FILE)
    # Platform values are {label, category} mappings (category = the marketplace tab the platform
    # browses under); a bare-string value is accepted as a label-only shorthand.
    platforms = {
        slug: (v if isinstance(v, dict) else {"label": str(v)}) | {"category": (v.get("category") if isinstance(v, dict) else None) or "Other"}
        for slug, v in (taxonomy.get("platforms") or {}).items()
    }
    capabilities = dict(taxonomy.get("capabilities") or {})
    capability_people_data = _people_data_map(taxonomy.get("capability_people_data"), "capability_people_data")
    proposed_people_data: dict[str, bool] = {}

    endpoints: list[dict] = []
    by_id: dict[str, dict] = {}
    provider_meta: dict[str, dict] = {}
    ceiling_params: dict[str, dict] = {}
    client_headers: dict[str, str] = {}
    partner_headers: dict[str, str] = {}
    # Sorted so a rebuild is deterministic; `<service>.yaml` is read right before
    # `<service>.extended.yaml`, and both land under the same provider (curation splits a
    # provider's core operations from the long tail across two files). Reading the core file first
    # makes it authoritative: its header facts and its endpoint ids win over the extended file's.
    docs = [schema.read_endpoint_file(path) for path in sorted(directory.glob("*.yaml"), key=_core_first)
            if path.name not in (CAPABILITIES_FILE, FX_FILE, ALIASES_FILE, CONTRACTS_FILE, ADAPTERS_FILE, ID_ALIASES_FILE)]
    defaults = schema.provider_defaults(docs)
    files = [(d.path, d.raw) for d in docs]
    doc_tier = {d.path: d.tier for d in docs}
    # Query parameters a provider takes on every call (AnyAPI's response-budget controls) are
    # declared once at the file header and merged into each endpoint's `input.queryParams`; the
    # endpoint's own declaration of a name wins. Resolved before any endpoint is read, so the core
    # file's block also reaches the extended file's endpoints.
    provider_query_params: dict[str, dict] = {}
    for path, doc in files:
        block = doc.get("queryParams")
        provider = doc.get("provider") or path.name.split(".")[0]
        if isinstance(block, dict) and block:
            provider_query_params.setdefault(provider, block)
    for path, doc in files:
        provider = doc.get("provider") or path.name.split(".")[0]
        # A capability a provider file proposes is not yet in the shared taxonomy, but it is
        # already the join key of its endpoints — carry its description so the API can label it.
        for cap, desc in (doc.get("proposed_capabilities") or {}).items():
            capabilities.setdefault(cap, desc)
        for cap, decided in _people_data_map(doc.get("proposed_people_data"), "proposed_people_data").items():
            if cap not in (doc.get("proposed_capabilities") or {}):
                raise ValueError(f"{path.name}: proposed_people_data names no proposed capability: {cap}")
            if proposed_people_data.setdefault(cap, decided) != decided:
                raise ValueError(f"{path.name}: proposed_people_data {cap}: {str(decided).lower()} disagrees with "
                                 "another provider file's proposal")
            capability_people_data.setdefault(cap, decided)
        # Provider-wide facts live once at the top of the file, not on every endpoint; the detail
        # view reunites them with the endpoint. `<service>.extended.yaml` fills only what its core
        # file left blank, so the curated file stays authoritative.
        meta = provider_meta.setdefault(provider, {})
        for key, value in (("limits", doc.get("limits")),
                           ("pricing_url", doc.get("pricing_url")),
                           ("docs", (doc.get("source") or {}).get("docs"))):
            if value and not meta.get(key):
                meta[key] = str(value)
        # The provider's cache policy (docs/context/architecture/archive.md): one licence judgment
        # at the file header covers every endpoint below it; an endpoint's own `cache:` overrides.
        # Kept as the dict/provenance form, not stringified — archive.policy reads `mode` from it.
        _validate_cache(doc.get("cache"), header=True)
        if doc.get("cache") and not meta.get("cache"):
            meta["cache"] = doc["cache"]
        # A provider that accepts a caller ceiling as a query param states it once.
        rule = doc.get("ceiling_param")
        if isinstance(rule, dict):
            ceiling_params.setdefault(provider, rule)
        # A provider that splits usage per customer names the header for treg's per-team code.
        header = doc.get("client_header")
        if isinstance(header, str) and header:
            client_headers.setdefault(provider, header.lower())
        header = doc.get("partner_header")
        if isinstance(header, str) and header:
            partner_headers.setdefault(provider, header.lower())
        for raw in doc["endpoints"]:
            raw = schema.merge(raw, defaults.get(provider))
            row = schema.parse_row(raw, path.name)
            v2 = isinstance(row, schema.V2Row)
            if "cache" not in raw and meta.get("cache") is not None:
                raw = {**raw, "cache": meta["cache"]}
            if "response_retention" not in raw and doc.get("response_retention") is not None:
                raw = {**raw, "response_retention": doc["response_retention"]}
            # Same inheritance for the provider's SUCCESS rule. A vendor's "HTTP 200 always, read
            # `code`" convention is one fact about the whole provider, and stating it per endpoint
            # means an ingest that adds routes silently ships them without one, and settle.py bills
            # the estimate when it cannot tell a failure from a hit.
            if "expect" not in raw and doc.get("expect") is not None:
                if v2:
                    raise schema.CatalogSchemaError(
                        f"{path.name}:{raw['id']}: a v2 row cannot inherit the header's expect in "
                        "today's spelling; declare its own or move the header's into defaults")
                raw = {**raw, "expect": doc["expect"]}
            if provider in provider_query_params:
                raw = {**raw, "input": _with_query_params(raw.get("input"), provider_query_params[provider])}
            effective_async = effective_async_descriptor(
                doc.get("async"), False if v2 and "async" in raw and raw["async"] is None else raw.get("async"))
            if effective_async is not None:
                raw = {**raw, "async": effective_async}
            # A price table's floor rides with the cost so every price surface can show the honest
            # range instead of the fallback ceiling alone (cost_view derives `usd_min` from it).
            floor = _table_floor(raw.get("cost"), raw.get("input"))
            if floor is not None:
                raw = {**raw, "cost": {**raw["cost"], "table_min": floor}}
            span = _table_rate(raw.get("cost"))
            if span is not None:
                raw = {**raw, "cost": {**raw["cost"], "table_rate": list(span[:2]),
                                        "table_rate_unit": span[2]}}
            if v2:
                kept = {k: v for k, v in raw.items() if k not in schema.v2.RESOLVED_KEYS}
                ep = {**_normalize(kept, provider, directory), "tier": doc_tier[path]}
                ep.update(schema.served(row, ep["input"]))
                if (floor := _table_floor(schema.v2.floor_rows(ep["price"], ep["input"]), ep["input"])) is not None:
                    ep["cost"]["table_min"] = floor
                if (span := _table_rate(ep["cost"])) is not None:
                    ep["cost"].update(table_rate=list(span[:2]), table_rate_unit=span[2])
            else:
                ep = _normalize(raw, provider, directory)
            if (quoted := _table_default(ep)) is not None:
                ep["cost"] = {**ep["cost"], "table_default": quoted}
            if ep["id"] in by_id:
                raise schema.CatalogSchemaError(f"{path.name}: duplicate endpoint id {ep['id']}")
            if ":" in ep["id"]:
                raise schema.CatalogSchemaError(
                    f"{path.name}: endpoint id {ep['id']} contains ':', which starts a call variant")
            ep["people_data"] = raw.get("people_data")
            by_id[ep["id"]] = ep
            # Marked endpoints stay addressable by id so a caller holding yesterday's id gets the
            # provider's retirement story and replacement. Browse/search/census all read
            # `endpoints`, so omitting the row here removes it from every discovery surface without
            # turning a known retirement into an unexplained 404.
            if not ep["status"]:
                endpoints.append(ep)

    for ep in by_id.values():
        _resolve_people_data(ep, capability_people_data)
    for ep in endpoints:  # a platform seen only in provider files still deserves a label
        platforms.setdefault(ep["platform"], {"label": ep["platform"], "category": "Other"})
    # Routing: contracts + adapters, each adapter verified against its endpoint's fixtures, then one
    # GENERATED `treg.<capability>` row per capability with ≥ 2 verified children (routing/synthetic).
    contracts, adapters = _load_routing(directory, by_id)
    id_aliases = _read_id_aliases(directory, by_id)
    by_id, adapters = EndpointIndex(by_id, id_aliases), EndpointIndex(adapters, id_aliases)
    aliases = {
        str(k).lower(): [str(v).lower() for v in (vals if isinstance(vals, list) else [vals])]
        for k, vals in (_read_yaml(directory / ALIASES_FILE).get("aliases") or {}).items()
    }
    fx_doc = _read_yaml(directory / FX_FILE) or {}
    fx = dict(fx_doc.get("rates_to_usd") or {"USD": 1.0})
    # Each entry is a {usd, basis, source, checked} block; only the rate is served, and `usd: null`
    # (no published per-credit price) is kept as an explicit None so display stays native.
    credit_rates = {
        str(service): (v.get("usd") if isinstance(v, dict) else v)
        for service, v in (fx_doc.get("credit_rates_usd") or {}).items()
    }
    shared_plans = {
        str(service): {"usd": v.get("usd"), "fee_usd_month": v.get("fee_usd_month")}
        for service, v in (fx_doc.get("credit_rates_usd") or {}).items()
        if isinstance(v, dict) and v.get("kind") == "treg_shared_plan"
    }
    trial_pools = {
        str(service): int(v.get("trial_calls_per_team_day") or 0)
        for service, v in (fx_doc.get("credit_rates_usd") or {}).items()
        if isinstance(v, dict) and v.get("kind") == "treg_trial"
    }
    # Same shape one level deeper: service -> meter -> {usd, basis, source, checked}. A provider
    # bills in several meters at once (Majestic has three), so the meter name is part of the key.
    unit_rates = {
        str(service): {str(meter): (v.get("usd") if isinstance(v, dict) else v)
                       for meter, v in (meters or {}).items()}
        for service, meters in (fx_doc.get("unit_rates_usd") or {}).items()
    }
    rates_checked: dict[str, dict[str, str]] = {}
    for section in ("credit_rates_usd", "unit_rates_usd"):
        for service, entry in (fx_doc.get(section) or {}).items():
            for meter, v in ({"": entry} if section == "credit_rates_usd" else entry or {}).items():
                if isinstance(v, dict) and v.get("checked"):
                    rates_checked.setdefault(str(service), {})[str(meter)] = str(v["checked"])
    # A title renames a job for people only, so one naming no job is a typo: fail the load, loudly.
    capability_titles = dict(taxonomy.get("capability_titles") or {})
    if unknown := sorted(set(capability_titles) - set(capabilities)):
        raise ValueError(f"capability_titles name no capability: {', '.join(unknown)}")
    if unknown := sorted(set(capability_people_data) - set(capabilities)):
        raise ValueError(f"capability_people_data names no capability: {', '.join(unknown)}")
    cat = Catalog(fx=fx, credit_rates=credit_rates, rates_checked=rates_checked, unit_rates=unit_rates,
                  shared_plans=shared_plans, trial_pools=trial_pools, platforms=platforms,
                  capabilities=capabilities, capability_titles=capability_titles,
                  capability_people_data=capability_people_data, endpoints=endpoints, by_id=by_id,
                  provider_meta=provider_meta, ceiling_params=ceiling_params, client_headers=client_headers, partner_headers=partner_headers, aliases=aliases,
                  contracts=contracts, adapters=adapters, id_aliases=id_aliases)
    from .routing.synthetic import routed_endpoint
    serving = _by_capability(endpoints, adapters)
    for cap, contract in contracts.items():
        if not contract.routed:  # admission-only contract: never a treg.<capability> row
            continue
        row = routed_endpoint(contract, serving.get(cap, []), adapters, cat.cost_view, _table_price)
        if row is not None and row["id"] not in by_id:
            _resolve_routed_people_data(row, by_id, capability_people_data)
            by_id[row["id"]] = row
            endpoints.append(row)
    return cat


def _read_id_aliases(directory: Path, by_id: dict[str, dict]) -> dict[str, str]:
    aliases = _read_yaml(directory / ID_ALIASES_FILE).get("aliases") or {}
    for alias, endpoint_id in aliases.items():
        if alias in by_id:
            raise schema.CatalogSchemaError(f"{ID_ALIASES_FILE}: {alias} is already a tool's id")
        if endpoint_id not in by_id:
            raise schema.CatalogSchemaError(f"{ID_ALIASES_FILE}: {alias} names no tool: {endpoint_id}")
    return aliases


def _people_data_map(value: object, where: str) -> dict[str, bool]:
    if value is None:
        return {}
    if not isinstance(value, dict) or any(not isinstance(v, bool) for v in value.values()):
        raise ValueError(f"{where} maps a capability id to true or false")
    return dict(value)


def _resolve_people_data(ep: dict, by_capability: dict[str, bool]) -> None:
    decided = ep["people_data"]
    if decided is None:
        decided = by_capability.get(ep["capability"])
    ep["people_data_set"] = decided is not None
    ep["people_data"] = decided is True


def _resolve_routed_people_data(row: dict, by_id: dict[str, dict], by_capability: dict[str, bool]) -> None:
    row["people_data"] = None
    _resolve_people_data(row, by_capability)
    if not row["people_data"] and any(by_id[c]["people_data"] for c in row["routed_children"]):
        row["people_data"] = row["people_data_set"] = True


def _load_routing(directory: Path, by_id: dict[str, dict]):
    from .routing.contracts import load_routing

    def _example(ep: dict):
        # Async routing adapts the terminal poll document, not the submission acknowledgement.
        # The ordinary example remains the public "what this endpoint returns immediately" body.
        name = ep.get("terminal_example_file") if ep.get("async") else ep.get("example_file")
        if not name:
            return None
        try:
            return json.loads((directory / EXAMPLES_DIRNAME / name).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
    return load_routing(directory, by_id, _read_yaml, _example)


# The subject an endpoint is ABOUT, within its platform — the section a platform page files it
# under. Order matters: the first hit wins, so the specific keys ("showcase", "hashtag") sit ahead of
# the general ones they contain a word of. Deliberately shared across platforms: a douyin "comment"
# route and a tiktok one belong under the same heading, and one table beats sixty bespoke ones.
DOMAIN_KEYWORDS: tuple[tuple[str, str], ...] = (
    ("backlink", "backlinks"), ("llm_mention", "mentions"), ("llm_response", "ai answers"),
    ("llm_scraper", "ai answers"), ("llm", "ai answers"), ("keyword", "keywords"), ("serp", "serp"),
    ("shop", "shop"), ("showcase", "shop"), ("product", "shop"),
    ("ads", "ads"), ("ad_", "ads"),
    ("analytics", "analytics"), ("creator", "creator"), ("search", "search"),
    ("hashtag", "hashtag"), ("challenge", "hashtag"),
    ("comment", "video"), ("video", "video"), ("post", "video"), ("aweme", "video"),
    ("music", "music"), ("sound", "music"), ("live", "live"),
    ("user", "user"), ("profile", "user"), ("follow", "user"),
    ("feed", "feed"), ("publish", "publishing"),
)
DOMAIN_OTHER = "other"
# Path segments that say how a route is CALLED, not what it is about: DataForSEO ends every
# synchronous route in `/live`; the same trap for a version prefix or a `/json` suffix.
DOMAIN_NOISE = {"live", "task_post", "task_get", "task_ready", "tasks_ready", "tasks_fixed",
                "json", "html", "xml", "api", "rest", "open", "web", "app", "mobile", "desktop",
                # provider BRAND/family segments: how the vendor organises its API, not what the
                # route is about. `web_vN` is the "web" delivery marker with a version glued on
                # (TikHub's `/xiaohongshu/web_v3/…`).
                "dataforseo_labs", "appendix", "ai_optimization", "web_v2", "web_v3", "web_v4"}
_VERSION_SEG = re.compile(r"v\d+(?:\.\d+)*")
_WORD_SEG = re.compile(r"[a-z][a-z0-9_]*")
# The WHOLE words of a path segment — split on non-letters AND at camelCase humps, so a keyword
# matches a word boundary, never a fragment: `ads` must not fire inside `leads`/`threads`, `user`
# not inside `abuser`, while `searchAnalytics` still yields `search` + `analytics`.
_WORDS = re.compile(r"[A-Z]?[a-z]+")


def _domain(raw: dict, capability: str, platform: str) -> str:
    """Which section of its platform's page this endpoint belongs to.

    Four sources, best first: the yaml's own `domain:` (curation always wins), the capability id's
    middle segment (`tiktok.video.comments` → video — the taxonomy already encodes the subject), a
    keyword read off the path and summary, and failing that the path's own leading subject segment
    (`/v3/backlinks/anchors/live` → backlinks), which is usually how a provider organises its API.
    """
    explicit = str(raw.get("domain") or "").strip().lower()
    if explicit:
        return explicit
    parts = capability.split(".")
    if len(parts) >= 3 and parts[1]:
        return parts[1]
    segments = [s for s in str(raw.get("path") or "").split("/")
                if s and s.lower() not in DOMAIN_NOISE and not _VERSION_SEG.fullmatch(s.lower())]
    # The PATH only, never the summary. Prose says "the Live SERP API…" and "your own post…" about
    # endpoints that are neither, and one false heading is worse than a row in `other`: a section a
    # visitor doesn't trust is a section they stop reading. Match keywords at WORD boundaries, not by
    # raw substring. A stem key (`keyword` → `keywords`) still matches by prefix; a short key (`ads`,
    # `llm`) must hit a whole word, so `ads` ≠ `leads`/`adset`.
    words = [w.lower() for seg in segments for w in _WORDS.findall(seg)]
    for key, domain in DOMAIN_KEYWORDS:
        stem = key.rstrip("_")  # `ad_` → `ad`: the singular still matches the `ad`/`adGroup` word
        for w in words:
            if w.startswith(stem) and (len(stem) > 3 or w == stem):
                return domain
    # Only a GROUPING segment counts — one with an operation name after it. The last segment IS the
    # operation ("generate_xbogus"), and a section per operation is not a section at all.
    seg_lc = [s.lower() for s in segments]
    candidates = [s for s in seg_lc if s != platform and _WORD_SEG.fullmatch(s)]
    return candidates[0] if len(candidates) > 1 else DOMAIN_OTHER


def _effective_cost(raw: dict):
    """The price to display: the declared cost block, else the price the verifier OBSERVED.

    Providers that price per API family (DataForSEO) ship no per-route cost block, which left every
    row reading "—" even after live verification had recorded the provider's own stated charge.
    An observed price is real money that was actually billed — better display data than silence.
    Zero observed cost means the call was genuinely free (some routes bill nothing).

    An observed price is also the STRONGEST provenance the catalog has: the figure is what the
    provider itself reported charging for that exact call, on the date in `verified`. So the
    synthesized block carries `source: observed, confidence: verified` and needs no `source_url` —
    its evidence is the captured example response, not a page that might have moved since. Without
    a `verified` date there is no date to stand behind, and the price stays unprovenanced."""
    cost = raw.get("cost")
    if isinstance(cost, dict) and (cost.get("value") is not None or cost.get("table") is not None
                                   or cost.get("type") == "free"):
        return cost
    oc = raw.get("observed_cost")
    if oc is None:
        return cost or None
    when = str(raw.get("verified") or "")
    seen = {"source": "observed", "confidence": "verified", "checked": when} if when else {}
    if oc == 0:
        return {"type": "free", "value": 0, "currency": "USD", "per": 1, "unit": "call", **seen,
                "note": "no charge observed at verification"}
    return {"type": "per_call", "value": oc, "currency": "USD", "per": 1, "unit": "call", **seen,
            "note": "price observed at live verification (provider-reported charge)"}


_IGNORE_PATH = re.compile(r"(?:[A-Za-z0-9_][A-Za-z0-9_-]*|\[\*\])(?:\[\*\])*(?:\.[A-Za-z0-9_][A-Za-z0-9_-]*(?:\[\*\])*)*")


def _validate_cache(cache, *, header: bool = False, scope: str = "") -> None:
    if not isinstance(cache, dict):
        return
    if "sharing" in cache:
        if header:
            raise ValueError("cache.sharing is declared per endpoint, never on a provider header")
        if cache["sharing"] != "public":
            raise ValueError("cache.sharing accepts only 'public' (org and connection are the defaults)")
        if scope == "own_account":
            raise ValueError("cache.sharing: public is impossible on an own_account endpoint")
    if "ignore_paths" not in cache:
        return
    paths = cache["ignore_paths"]
    if (not isinstance(paths, list) or
            any(not isinstance(path, str) or not _IGNORE_PATH.fullmatch(path) for path in paths)):
        raise ValueError("cache.ignore_paths must be a list of dot paths with optional [*] array wildcards")


def _normalize(raw: dict, provider: str, directory: Path) -> dict:
    _validate_cache(raw.get("cache"), scope=str(raw.get("scope") or ""))
    capability = raw.get("capability") or ""
    platform = raw.get("platform") or (capability.split(".")[0] if capability else "other")
    verified = raw.get("verified")
    keeps_nothing = provider.lower() in _no_cache_providers()
    return {
        "id": str(raw["id"]),
        "provider": provider,
        "capability": capability,
        "platform": platform,
        "domain": _domain(raw, capability, platform),
        "scope": raw.get("scope") or "",
        "kind": str(raw.get("kind") or DEFAULT_KIND).strip().lower() or DEFAULT_KIND,
        "method": (raw.get("method") or "GET").upper(),
        "path": raw.get("path") or "",
        # Optional alternate provider host. Resolution accepts it only when the provider registry
        # maps this exact hostname to an approved HTTPS base URL and credential profile.
        "host": str(raw.get("host") or "").strip().lower(),
        "name": str(raw.get("name") or "").strip(),
        "summary": raw.get("summary") or "",
        **({"note": note} if (note := str(raw.get("note") or "").strip()) else {}),
        "input": raw.get("input") or {},
        "authorization_method": str(raw.get("authorization_method") or ""),
        "authorization_methods": list(raw.get("authorization_methods") or []),
        "authorization_paths": dict(raw.get("authorization_paths") or {}),
        "required_scopes": list(raw.get("required_scopes") or []),
        "required_resource": str(raw.get("required_resource") or ""),
        "token_type": str(raw.get("token_type") or ""),
        "test_request": raw.get("test_request") or {},
        **({"raw_response": raw["raw_response"]} if raw.get("raw_response") else {}),
        # The provider's OWN success rule ("HTTP 200 always; `code` 0 means it worked"); settle.py
        # reads it so a per_success endpoint with no routing adapter can still tell a vendor-side
        # failure from a hit.
        "expect": raw.get("expect") or None,
        "async": raw.get("async") or None,
        # Opaque shared-account objects created/read by legacy async endpoint pairs. Resolution
        # enforces `requires`; the buffered successful response persists every `produces` path.
        "resource_ownership": raw.get("resource_ownership") or None,
        # Where a job's status answer holds direct download links to its result file on the
        # provider's own server, and the row that reads that result through treg.
        "result_links": raw.get("result_links") or None,
        # User-visible long-lived objects created on a shared provider account.
        "managed_resource": raw.get("managed_resource") or None,
        # A metered 2xx too large to buffer (inline media): read to disk and settled from the
        # keys its usage terms read (application/call/settle.py `_spool_response`).
        "spooled_response": raw.get("spooled_response") is True,
        # The provider writes the credential treg injected into a successful answer (Meta's Graph
        # API puts `access_token` in its paging links): the call path masks this row's answers.
        "echoes_credential": raw.get("echoes_credential") is True,
        **({"provider_cost": raw["provider_cost"]} if raw.get("provider_cost") else {}),
        "platform_request": raw.get("platform_request") or None,
        **({"own_key_fallback": False} if raw.get("own_key_fallback") is False else {}),
        **({"platform_check": raw["platform_check"]} if raw.get("platform_check") else {}),
        **({"platform_query": raw["platform_query"]} if raw.get("platform_query") else {}),
        # Request fields that must carry the calling team's own label on treg's shared key, so
        # objects a provider keeps per label (monitors, schedules, feeds) stay one team's.
        "team_label": raw.get("team_label") or None,
        # Request fields that, when sent, may only name the caller's own verified email on treg's
        # shared key (an alert address), so a shared account never mails a stranger.
        "caller_email": raw.get("caller_email") or None,
        # How treg serves the catalog fallback after the team's own tool/credential ladder misses.
        # Absent means the provider credential is required. `anonymous` means the verified public
        # upstream route is called with no injected credential; catalog validation limits that
        # mode to free, read-only endpoints.
        "platform_auth": (
            str(raw["platform_auth"]).strip().lower()
            if raw.get("platform_auth") is not None else None
        ),
        "strict_query": raw.get("strict_query") is True,
        "strict_body": raw.get("strict_body") is True,
        "body_allowlist": raw.get("body_allowlist") is True,
        "cost": _effective_cost(raw),
        # Absent `tier` means core: the curated first wave predates the split, and treating an
        # unmarked endpoint as extended would hide it from the platform view entirely.
        "tier": raw.get("tier") or "core",
        # The archive's per-endpoint cache policy (absent ⇒ forbidden — see archive.policy);
        # inherited from the file header unless the endpoint declares its own.
        # Generated media and its task/result utilities must never replay shared-account ids.
        # Enforce this for core and generated extended rows without changing their public kind.
        # A deployment's no-cache providers (TREG_NO_CACHE_PROVIDERS) keep nothing either.
        "cache": "forbidden" if keeps_nothing or platform in {"image-gen", "video-gen", "voice-gen", "music-gen"} else raw.get("cache"),
        "response_retention": "forbidden" if keeps_nothing else raw.get("response_retention"),
        "verified": str(verified) if verified else None,
        "added": str(raw.get("added") or "") or None,
        # The first UTC day whose observations describe the service as it is now; ranking and the
        # published call figures drop the days before it (the provider replaced the service).
        "observed_from": str(raw.get("observed_from") or "") or None,
        # {status, means} — a status the provider uses for "asked and answered: no result" (PDL
        # 404s a person it has no record of). Only endpoints with evidenced miss semantics carry
        # it; for everything else an error status means what it says.
        "miss": raw.get("miss") or None,
        # {status, when?, means} — the provider's answer for "the target itself does not exist" (a
        # scraped site's own 404): a routed call ends with it instead of asking the next provider.
        "not_found": raw.get("not_found") or None,
        # A provider can retire/move a route after an agent has cached its id. Keep that id in
        # `by_id`, but remove it from discovery and return the migration story on direct lookup.
        "status": str(raw.get("status") or "").strip().lower(),
        "status_note": str(raw.get("status_note") or "").strip(),
        # A route that WORKS upstream but that treg's own plan cannot serve. Unlike `status` it
        # stays in discovery (a team's own key may serve it) but is never a platform offer.
        "platform_blocked": str(raw.get("platform_blocked") or "").strip(),
        # The one treg account (a `TREG_PLATFORM_ACCOUNTS` label, or `primary`) that serves this
        # row, for a provider whose keys each work on one product only. Absent on every other row.
        **({"platform_account": str(raw["platform_account"]).strip()} if raw.get("platform_account") else {}),
        "superseded_by": str(raw.get("superseded_by") or "").strip(),
        "docs_url": raw.get("docs_url") or "",
        "example_file": _example_file(raw, directory),
        "terminal_example_file": _declared_example_file(raw.get("terminal_example_response"), directory),
    }


def _example_file(raw: dict, directory: Path) -> str | None:
    """The captured example response's filename, or None when it isn't on disk.

    Only the BASENAME of the declared path is honoured — examples live in one flat directory, and a
    data file must never be able to point the server at an arbitrary path.
    """
    declared = raw.get("example_response") or f"{EXAMPLES_DIRNAME}/{raw['id']}.json"
    return _declared_example_file(declared, directory)


def _declared_example_file(declared: object, directory: Path) -> str | None:
    if not declared:
        return None
    name = Path(str(declared)).name
    if not name.endswith(".json"):
        return None
    return name if (directory / EXAMPLES_DIRNAME / name).is_file() else None


def example_path(endpoint_id: str) -> Path | None:
    """Filesystem path of a KNOWN endpoint's example response, or None.

    The id is resolved through the loaded catalog first, so nothing a caller types is ever joined
    into a path — traversal attempts simply miss the lookup.
    """
    ep = load().by_id.get(endpoint_id)
    if ep is None or not ep["example_file"]:
        return None
    return CATALOG_DIR / EXAMPLES_DIRNAME / ep["example_file"]


_COST_EVIDENCE = frozenset({"note", "source", "source_url", "checked", "confidence"})


def cost_row(ep: dict, cat: Catalog) -> dict | None:
    """An endpoint's price as a comparison row shows it: the cost view without its evidence."""
    cost = cat.cost_view(ep["cost"], ep["provider"])
    return {k: v for k, v in cost.items() if k not in _COST_EVIDENCE} if cost else cost


_QUOTE_COST = frozenset({"type", "value", "currency", "per", "unit", "usd", "usd_min", "varies", "display_usd",
                         "display_unit", "display_prefix", "display_suffix", "rate_usd", "rate_usd_min", "rate_unit",
                         "trial_calls_per_team_day"})


def quote_cost(cost: dict | None) -> dict | None:
    """A cost as one line of a routed quote reads it: the price and its unit, not how it settles.
    What every row would repeat is left out: `per` 1, a USD `value` (it is `usd`), and the `unit` of a
    price per one of them (the `type` says it)."""
    if not cost:
        return cost
    usd_native = cost.get("currency", "USD") == "USD" and cost.get("usd") is not None
    per_one = (cost.get("per") or 1) == 1
    return {k: v for k, v in cost.items() if k in _QUOTE_COST
            and not (k == "per" and per_one)
            and not (k in ("value", "currency") and usd_native)
            and not (k == "unit" and per_one and cost.get("usd") is not None)}


def sibling_view(ep: dict, provider_display: str, cat: Catalog) -> dict:
    """One row of an endpoint's comparison with the other providers of its job; the full view is
    that endpoint's own detail."""
    return {
        "id": ep["id"],
        "provider": ep["provider"],
        "provider_display": provider_display,
        "name": ep.get("name") or "",
        "scope": ep["scope"],
        "kind": ep.get("kind") or DEFAULT_KIND,
        "cost": cost_row(ep, cat),
        "platform_eligible": cat.platform_eligible(ep),
        "status": ep.get("status") or None,
        "status_note": ep.get("status_note") or None,
        "superseded_by": ep.get("superseded_by") or None,
        "verified": ep["verified"],
        "params": [k for where in ("pathParams", "queryParams", "body")
                   if isinstance(params := (ep.get("input") or {}).get(where), dict) for k in params],
    }


_PARAM_SLOTS = ("queryParams", "pathParams", "body", "headers")


def public_input(inp: dict | None) -> dict | None:
    """A row's input as agents read it: each parameter spec without `linkedin`, which only the
    people opt-out check reads."""
    if not inp:
        return None
    return {where: _public_block(where, value) for where, value in inp.items()}


def _public_block(where: str, value: object) -> object:
    if where not in _PARAM_SLOTS or not isinstance(value, dict):
        return value
    if where == "body" and params.body_fields(value)[0] is not value:
        return _public_spec(value)
    return {name: _public_spec(spec) for name, spec in value.items()}


def _public_spec(spec: object) -> object:
    if not isinstance(spec, dict):
        return spec
    out = {key: value for key, value in spec.items() if key != "linkedin"}
    if isinstance(props := spec.get("properties"), dict):
        out["properties"] = {name: _public_spec(child) for name, child in props.items()}
    if isinstance(spec.get("items"), dict):
        out["items"] = _public_spec(spec["items"])
    return out


def endpoint_view(ep: dict, provider_display: str, cat: Catalog | None = None, *,
                  detail: bool = False) -> dict:
    """The public JSON shape of one endpoint (the dashboard + CLI render this). `detail` is the
    endpoint's own page, which alone carries the row's `note`: lists and search leave it out."""
    return {
        "id": ep["id"],
        "provider": ep["provider"],
        "provider_display": provider_display,
        "name": ep.get("name") or "",
        "summary": ep["summary"],
        **({"note": ep["note"]} if detail and ep.get("note") else {}),
        "method": ep["method"],
        "path": ep["path"],
        "scope": ep["scope"],
        "tier": ep["tier"],
        "kind": ep.get("kind") or DEFAULT_KIND,
        **({
            "authorization_method": ep.get("authorization_method") or None,
            "authorization_methods": ep.get("authorization_methods") or [],
            "authorization_paths": ep.get("authorization_paths") or {},
            "required_scopes": ep.get("required_scopes") or [],
            "required_resource": ep.get("required_resource") or None,
            "token_type": ep.get("token_type") or None,
        } if ep.get("authorization_methods") or ep.get("authorization_method") else {}),
        "domain": ep.get("domain") or DOMAIN_OTHER,
        "call_template": call_template(ep),
        "cost": cat.cost_view(ep["cost"], ep["provider"]) if cat else ep["cost"],
        "async": ep.get("async"),
        "platform_eligible": cat.platform_eligible(ep) if cat else None,
        **({"platform_auth": "anonymous"} if ep.get("platform_auth") == "anonymous" else {}),
        "platform_blocked": ep.get("platform_blocked") or None,
        "miss": ({k: v for k, v in ep["miss"].items() if k not in ("when", "plugin", "ok_when", "ok_plugin")}
                 if isinstance(ep.get("miss"), dict) and "status" in ep["miss"] else None),
        **({"not_found": {k: v for k, v in ep["not_found"].items() if k != "when"}} if isinstance(ep.get("not_found"), dict) else {}),
        # Only direct-id lookups can return a marked row; discovery surfaces never include one.
        "status": ep.get("status") or None,
        "status_note": ep.get("status_note") or None,
        "superseded_by": ep.get("superseded_by") or None,
        "verified": ep["verified"],
        "added": ep.get("added") or None,
        "docs_url": ep["docs_url"],
        "has_example": bool(ep["example_file"]),
        "input": public_input(ep.get("input")),
        **({"strict_query": True} if ep.get("strict_query") else {}),
        **({"strict_body": True} if ep.get("strict_body") else {}),
        **({"body_allowlist": True} if ep.get("body_allowlist") else {}),
        # also carries what the input spec can't: a bare body vs an ARRAY of tasks (dataforseo)
        "test_request": ep.get("test_request") or None,
        **({"routed_children": list(ep.get("routed_children") or [])} if ep.get("kind") == "routed" else {}),
        **({"miss_billed_by": _charging_on_miss(ep, cat)} if detail and cat and ep.get("kind") == "routed" else {}),
    }


def _charging_on_miss(ep: dict, cat: Catalog) -> list[str]:
    """The children of a routed `ep` that charge for an answer counted as a miss: the ones its
    price note counts, so a child priced at $0 is left out."""
    return [i for i in ep.get("miss_billed_by") or ()
            if i in cat.by_id and (cat.cost_view(cat.by_id[i].get("cost"), cat.by_id[i]["provider"]) or {}).get("usd")]


MAX_ROUTED_CHILDREN = 5  # children shown under a routed parent in discovery; the rest are in `catalog get`


def routed_discovery_on() -> bool:
    """`TREG_ROUTED_DISCOVERY`: whether search leads a capability with its routed row (the one
    switch every surface reads, see `group_routed`). Off, the agent-facing files stop teaching
    routed ids too, or the docs and the catalog disagree and the agent trusts the docs."""
    from ...config import get_settings
    return str(get_settings().routed_discovery).strip().lower() not in ("off", "0", "false", "no")


def routed_parent(cat: Catalog, capability: str | None) -> dict | None:
    """The routed row (`treg.<capability>`) a job leads with, or None where the job has none."""
    parent = cat.by_id.get(f"treg.{capability}") if capability else None
    return parent if parent is not None and parent.get("kind") == "routed" and routed_live(parent, cat) else None


def routed_live(ep: dict, cat: Catalog) -> bool:
    """Whether a routed row has a child this deployment can still offer: one that is neither
    marked nor paused. A row with none would answer every call with no provider to ask."""
    if not paused_providers():
        return True
    return any((child := cat.by_id.get(cid)) is not None and not child.get("status") and not paused(child)
               for cid in ep.get("routed_children") or ())


def group_routed(rows: list[dict], key=lambda r: r, max_children: int | None = None) -> list[dict]:
    """Discovery order with routed parents FIRST: a capability that has a routed row in `rows` is
    shown as a group — the parent at the position its best member earned, its children (same
    capability) right under it — and everything else keeps its order. Relevance still decides
    where the group sits; within it, "let treg choose" leads and the specific providers follow.

    `max_children` caps each group: a search page is a list of JOBS, and one capability's 24
    providers must not eat the whole result budget. The children kept are the best-ranked ones;
    the parent row is stamped `children_hidden` = how many were cut, and the full ranked list is
    one `catalog get <parent>` away.

    `TREG_ROUTED_DISCOVERY=off` turns the STEERING off and returns the rows untouched: routed
    endpoints stay callable, priced and reachable by id — search simply stops leading with them, as
    it did before routing shipped. Whether the router answers well and whether every agent should
    be pointed at it by default are different questions; this is the switch for the second one."""
    if not routed_discovery_on():
        # A routed row still matches keyword search on its own summary, so off drops it too.
        return [r for r in rows if key(r).get("kind") != "routed"]
    routed_caps = {key(r)["capability"] for r in rows if key(r).get("kind") == "routed"}
    if not routed_caps:
        return rows
    first_pos: dict[str, int] = {}
    for i, r in enumerate(rows):
        first_pos.setdefault(key(r)["capability"], i)
    def _k(item):
        i, r = item
        v = key(r)
        if v["capability"] in routed_caps:
            return (first_pos[v["capability"]], 0 if v.get("kind") == "routed" else 1, i)
        return (i, 0, i)
    ordered = [r for _, r in sorted(enumerate(rows), key=_k)]
    if max_children is None:
        return ordered
    out: list[dict] = []
    shown: dict[str, int] = {}
    parents: dict[str, dict] = {}
    for r in ordered:
        v = key(r)
        cap = v["capability"]
        # An approved hub tool of this job stays in its group and is never cut: it is not one of
        # the router's providers, and `catalog get <parent>` would not list it.
        if cap in routed_caps and v.get("kind") not in ("routed", "hub"):
            if shown.get(cap, 0) >= max_children:
                if cap in parents:
                    parents[cap]["children_hidden"] = parents[cap].get("children_hidden", 0) + 1
                continue
            shown[cap] = shown.get(cap, 0) + 1
        elif v.get("kind") == "routed":
            parents[cap] = v
        out.append(r)
    return out


def endpoint_context(ep: dict, cat: Catalog) -> dict:
    """The join keys an endpoint row needs to stand ALONE (search results, the detail view) — inside
    a platform page these are implied by the page itself, so `endpoint_view` leaves them out."""
    return {
        "capability": ep["capability"],
        "capability_description": cat.capabilities.get(ep["capability"], ""),
        "platform": ep["platform"],
        "platform_label": cat.platforms.get(ep["platform"], {}).get("label", ep["platform"]),
    }


def domain_rows(pairs: list[tuple[dict, dict]], capabilities: dict[str, str],
                titles: dict[str, str]) -> list[dict]:
    """One platform's `(endpoint, view)` pairs as the LEDGER the platform page renders: domain
    sections, each holding merged rows (a job several providers do) before single rows.

    The ordering is decided here rather than in the browser so every client — and every screenshot —
    agrees on it: `other` last because it is the junk drawer, the rest busiest-first because the
    biggest section is the one a visitor came for, and merged before single because a comparable job
    is worth more than a lone route.
    """
    by_cap: dict[str, list[dict]] = {}
    rows: list[dict] = []
    for ep, view in pairs:
        if ep["capability"]:
            by_cap.setdefault(ep["capability"], []).append(view)
        else:
            # `name` is the curated short title; `summary` is documentation prose and can run to a
            # paragraph, so it leads a row only until a name exists for that endpoint.
            rows.append({"kind": "single", "capability": None,
                         "description": view["name"] or view["summary"],
                         "domain": view["domain"], "endpoints": [view]})

    def _ep_rank(v: dict):
        # Within one capability: cheapest first (free counts as cheapest; unpriced last — an
        # unknown price must not lead a comparison), then the curated core route before ingested
        # ones, then live-verified before unproven, then stable alpha.
        usd = (v.get("cost") or {}).get("usd")
        return (usd is None, usd if usd is not None else 0.0,
                v.get("tier") != "core", not v.get("verified"),
                v.get("provider") or "", v["id"])

    for cap, eps in by_cap.items():
        eps.sort(key=_ep_rank)
        title = capabilities.get(cap, "") or cap
        # A capability only ONE provider implements is not a comparison, so it does not merge: it
        # becomes a row per endpoint, each led by its own summary, same as an unmapped route. Folding
        # a provider's two takes on one job into a single row would show one route and the OTHER's
        # price. The capability id stays on every row either way; it is a join key, never a heading.
        if len({e["provider"] for e in eps}) > 1:
            # The row files under the domain most of its providers give it, not the cheapest
            # one's alone: one provider's odd `search` pulled a SERP job out of `serp`.
            domains = [e["domain"] for e in eps]
            # `title` is the short name a person scans; `description` stays whole for agents.
            rows.append({"kind": "merged", "capability": cap, "description": title,
                         "title": titles.get(cap),
                         "domain": max(domains, key=domains.count), "endpoints": eps})
            continue
        rows += [{"kind": "single", "capability": cap, "description": e["name"] or e["summary"] or title,
                  "domain": e["domain"], "endpoints": [e]} for e in eps]

    sections: dict[str, list[dict]] = {}
    for row in rows:
        sections.setdefault(row["domain"], []).append(row)
    for section in sections.values():
        # merged first (a comparable job beats a lone route), then the widely-supported jobs — the
        # ones the most providers implement, i.e. the popular ones — before the niche, then alpha.
        section.sort(key=lambda r: (r["kind"] != "merged", -len(r["endpoints"]), r["description"].lower()))
    order = sorted(sections, key=lambda d: (d == DOMAIN_OTHER, -len(sections[d]), d))
    return [{"domain": d, "rows": sections[d]} for d in order]


def _id_shape(endpoint_id: str) -> tuple[str, list[str]]:
    """`(provider, comparable tokens)` for an endpoint id.

    Keep the first segment whole, including provider hyphens. In the second segment `x` marks
    the extended tier on direct ids and names the platform on routed ids.
    """
    endpoint_id = endpoint_id.partition("?")[0].partition("#")[0]
    head, _, rest = endpoint_id.strip().lower().partition(".")
    if head != "treg" and rest.startswith("x."):
        rest = rest[2:]
    return head, [t for t in _SPLIT.split(rest) if t]


def _provider_spelling(provider: str) -> str:
    return re.sub(r"[^a-z0-9]", "", provider)


def _near_id_usable(ep: dict, cat: Catalog, keep: Callable[[dict], bool] | None) -> bool:
    if ep.get("status") or paused(ep) or (keep is not None and not keep(ep)):
        return False
    if ep.get("kind") == "routed":
        if not routed_discovery_on():
            return False
        return any(
            (child := cat.by_id.get(cid)) is not None
            and not child.get("status")
            and not paused(child)
            and (keep is None or keep(child))
            for cid in ep.get("routed_children") or ()
        )
    return True


def near_ids(endpoint_id: str, cat: Catalog, limit: int = 3, *,
             keep: Callable[[dict], bool] | None = None) -> list[str]:
    """Real ids close to one that doesn't exist — for the answer to an unknown id.

    An id is not free text: an agent that has one and is told only "no endpoint 'x'" has hit a dead
    end mid-plan, and the usual next move is to invent another id and fail again. Almost every real
    miss is a singular/plural slip (`lusha.company-signals` for `lusha.companies-signals`) or a
    stale id we retired, and both are one comparison away from the right answer.

    Deliberately cheap and predictable, in this order: same provider and the same remaining segments
    ignoring the tier marker, then a shared-token overlap ranked by how much of the id matched. No
    edit-distance library, no fuzzy threshold to tune. `keep` lets a caller limit suggestions
    to the endpoints available on its surface.
    """
    provider, want = _id_shape(endpoint_id)
    if not want:
        return []
    want_set = set(want)
    # SAME PROVIDER ONLY. Two reasons, and the second is the load-bearing one. A suggestion is a
    # claim that the caller mistyped, and `apollo.people.email.find` is not a typo for
    # `hunter.people.email.find` — it is a different vendor, a different price and a different
    # credential. On a path that spends money, "did you mean <competitor>?" is provider routing
    # wearing a spellcheck's clothes, which is exactly what treg does not do:
    # treg compares providers side by side and the CALLER chooses.
    if provider != "treg" and provider not in cat.provider_meta:
        spelling = _provider_spelling(provider)
        if not spelling:
            return []
        matches = [name for name in cat.provider_meta if _provider_spelling(name) == spelling]
        if len(matches) != 1:
            return []
        provider = matches[0]
    exact, scored = [], []
    for eid, ep in cat.by_id.items():
        if ep.get("provider") != provider or not _near_id_usable(ep, cat, keep):
            continue
        _, have = _id_shape(eid)
        if not have:
            continue
        if have == want:      # the same id but for a tier marker — collect ALL, don't return the
            exact.append(eid)  # first: ids that normalise identically are equally good answers
            continue
        overlap = len(want_set & set(have))
        if not overlap or overlap < len(want_set) - 1:
            continue
        scored.append((-overlap, len(set(have) - want_set), eid))
    if exact:
        return sorted(exact)[:limit]
    scored.sort()
    return [eid for _, _, eid in scored[:limit]]


def unknown_id_hint(endpoint_id: str, cat: Catalog) -> str:
    """The one-line "so what do I do now" for an id that isn't in the catalog."""
    near = near_ids(endpoint_id, cat)
    if near:
        return "did you mean " + ", ".join(near) + "?"
    tail = endpoint_id.split(".")[-1].replace("-", " ").replace("_", " ")
    return f"search for it instead: treg catalog search {tail!r}"


_SPLIT = re.compile(r"[^a-z0-9\u3400-\u9fff]+")

# what a token hit is worth, by where it landed
W_CAPABILITY = 3   # capability id/description + platform label/slug — the curated vocabulary
W_SUMMARY = 2      # the endpoint's own one-line description
W_PATH = 1         # id, path, provider — a hit here is incidental as often as it is meaningful


def _tokens(text: str) -> list[str]:
    return [t for t in _SPLIT.split(text.lower()) if t]


# Pure function words. They carry no meaning about WHICH endpoint, but each one inflates the query's
# token count — and with it the number of real words a row must match to be admitted. "trending
# repositories on github this week" is a 3-word query wearing 6 tokens; dropping these makes the
# miss allowance apply to the words that matter. Never words that select ("open", "search", "list").
_STOPWORDS = frozenset("""a an and are as at be by can do does for from how i in is it its me my
    of on or that the this to was what when where which who will with you your""".split())


def content_words(text: str) -> list[str]:
    """The distinct words of `text` that search would score, in order: no function words, no
    single letters. Each one costs search a pass over the catalog."""
    return list(dict.fromkeys(t for t in _tokens(text) if t not in _STOPWORDS and len(t) > 1))


def _haystacks(ep: dict, cat: Catalog) -> list[tuple[int, str]]:
    plat = cat.platforms.get(ep["platform"], {})
    return [
        (W_CAPABILITY, " ".join((ep["capability"], cat.capabilities.get(ep["capability"], ""),
                                 cat.capability_titles.get(ep["capability"], ""),
                                 plat.get("label", ""), ep["platform"])).lower()),
        # `name` is OURS to word (summary stays the provider's, verbatim) — it is the one
        # per-endpoint field curation may write search vocabulary into, so it must be searched
        (W_SUMMARY, " ".join((ep.get("name") or "", ep["summary"])).lower()),
        (W_PATH, " ".join((ep["id"], ep["path"], ep["provider"])).lower()),
    ]


_CJK = re.compile(r"[\u3400-\u9fff]")


def _padded(text: str) -> str:
    """A haystack as space-separated words between spaces, so a word can be matched at its start
    or whole."""
    return " " + _SPLIT.sub(" ", text.lower()).strip() + " "


# A provider's name shorter than this matches whole (or with a plural "s"), never as the start of
# a longer word: "exa" must not find "exact". Any other short word still matches a word's start,
# so "web" finds "website" and "geo" "geolocation".
WHOLE_WORD_BELOW = 4


def _needles(variants: list[str], whole: bool = False) -> list[str]:
    """Each variant as it must appear at the START of a word: " search" matches "search" and
    "searches", never "research". With `whole` (the word is a short
    provider name) the first variant matches only whole, or with a plural "s". CJK has no spaces
    between words, so a CJK variant keeps matching anywhere."""
    out: list[str] = []
    for n, v in enumerate(variants):
        if _CJK.search(v):
            out.append(v)
            continue
        w = _SPLIT.sub(" ", v.lower()).strip()
        if whole and n == 0:
            out.extend((f" {w} ", f" {w}s "))
        else:
            out.append(" " + w)
    return out


def _search_fields(cat: Catalog) -> list[tuple[dict, list[tuple[int, str]]]]:
    """Every endpoint's weighted haystacks, built once per Catalog instance — search runs two
    passes (document frequency, then scoring) and rebuilding the joined strings per query per
    pass was the only real cost in either. Stored word-padded (`_padded`)."""
    cached = cat._search_fields
    if cached is None:
        cached = [(ep, [(w, _padded(text)) for w, text in _haystacks(ep, cat)]) for ep in cat.endpoints]
        object.__setattr__(cat, "_search_fields", cached)  # frozen dataclass, deliberate
    return cached


def _search_text(cat: Catalog) -> list[tuple[list[int], str, list[int]]]:
    """`_search_fields` turned on its side: for each field, every row's weight, every row's text
    joined into one string, and where each row starts in it. One `str.find` over the joined text
    replaces a Python loop over the rows, and search runs on the event loop."""
    cached = cat._search_text
    if cached is None:
        cached = []
        for column in zip(*(fields for _, fields in _search_fields(cat))):
            starts, at = [], 0
            for _, text in column:
                starts.append(at)
                at += len(text) + 1
            # No needle holds a newline, so a hit never spans two rows.
            cached.append(([w for w, _ in column], "\n".join(text for _, text in column), [*starts, at]))
        object.__setattr__(cat, "_search_text", cached)  # frozen dataclass, deliberate
    return cached


def _weights(needles: Iterable[str], cat: Catalog) -> list[int]:
    """For every row of `_search_fields`, the weight of its best field holding one of `needles`
    (0: none does)."""
    out = [0] * len(cat.endpoints)
    for weights, text, starts in _search_text(cat):
        for needle in needles:
            at = text.find(needle)
            while at >= 0:
                n = bisect_right(starts, at) - 1
                out[n] = max(out[n], weights[n])
                at = text.find(needle, starts[n + 1])
    return out


# A token matching more than this share of the catalog selects nothing — it may still add score
# where it matches, but a row is never punished for missing it. Statistical stopwords: "data",
# "api", "get" are corpus filler no hand list would keep up with, while "search" and "tiktok" stay
# required.
SOFT_DF_SHARE = 0.25


_SUFFIXES = ("ments", "ment", "ings", "ing", "ies", "es", "s", "ed", "y", "e")


def _stem(tok: str) -> str:
    """A word's stem for prefix matching: "companies" and "company" -> "compan", "enrichment" ->
    "enrich". Never shorter than five letters, so it stays a word's start rather than a fragment."""
    for suffix in _SUFFIXES:
        if tok.endswith(suffix) and len(tok) - len(suffix) >= 5:
            return tok[:-len(suffix)]
    return tok


def _match(query: str, cat: Catalog, stems: bool = False):
    """The shared matching pass behind `search` and `near_misses`: tokens, per-row best-field
    weights, idf, and the admission gate (which tokens are required, and how many must hit).
    `stems` lets each word also match as its stem's prefix (a provider-named search only)."""
    raw = _tokens(query)
    # single letters can never select ("K&L" tokenizes to k + l) - they only
    # inflated the number of matches a row needed elsewhere
    tokens = [t for t in raw if t not in _STOPWORDS and len(t) > 1] or raw
    if not tokens:
        return None
    short = _short_provider_names(cat)
    variants = [_needles([tok, *((_stem(tok),) if stems else ()), *cat.aliases.get(tok, ())], whole=tok in short)
                for tok in tokens]
    # A token that IS a platform slug ("tiktok", "linkedin") is the caller's hard filter, but idf
    # prices it low — half the catalog serves the big platforms — so rows matching a rarer facet
    # word ("followers") outranked rows matching the asked-for platform. Double the weight where a
    # platform token matches: same-pattern rows still sum identical floats, ties survive.
    boost = [2 if tok in cat.platforms else 1 for tok in tokens]
    rows = _search_fields(cat)
    # One column of row weights per DIFFERENT word: a list of tool ids pasted as a query says
    # "tikhub" and "fetch" dozens of times.
    by_word: dict[str, list[int]] = {}
    for tok, vs, b in zip(tokens, variants, boost):
        if tok not in by_word:
            by_word[tok] = [b * w for w in _weights(vs, cat)]
    if hidden := paused_providers():
        shown = [n for n, (ep, _) in enumerate(rows) if ep["provider"] not in hidden
                 and (ep.get("kind") != "routed" or routed_live(ep, cat))]
        rows = [rows[n] for n in shown]
        by_word = {tok: [column[n] for n in shown] for tok, column in by_word.items()}
    total = len(rows)
    columns = [by_word[tok] for tok in tokens]
    best: list[tuple[int, ...]] = list(zip(*columns))
    df = [total - column.count(0) for column in columns]
    idf = [math.log(1 + (total - d + 0.5) / (d + 0.5)) for d in df]
    required = [i for i, d in enumerate(df) if d <= SOFT_DF_SHARE * total] \
        or list(range(len(tokens)))
    need = len(required) - len(required) // 3
    return tokens, rows, best, idf, required, need


def search(query: str, cat: Catalog, limit: int = 25,
           platform: str | None = None, keep: Callable[[dict], bool] | None = None,
           ) -> tuple[list[tuple[dict, float]], int]:
    """`(ranked [(endpoint, score)], total_matches)` for a free-text query.

    MOST tokens must match — a query is a refinement, so "tiktok comments" must not return every
    tiktok endpoint, but agents write sentences, and demanding every word zeroed real queries on
    their filler: "company job postings hiring open jobs linkedin" found nothing while three
    endpoints matched 6 of its 7 words (see models.SearchMiss — the log this rule was read from).
    A query may miss one token in every three (2 words → both required, unchanged; 7 → 5 must hit).

    Each matched token scores its best field weight times its BM25 idf, so a word that matches half
    the catalog ("by": 558 endpoints) is worth almost nothing and a rare one ("postings": 4) decides
    the order — which is also what keeps the miss allowance safe: dropping a rare token costs more
    score than dropping filler, so a 7-of-7 fluff match cannot outrank a 6-of-7 match on substance.
    Rows matching the same tokens in the same fields still tie EXACTLY (same floats from the same
    sums), which `rank_band`'s tie sweep and the evidence rerank both depend on. Remaining ties
    break to core-before-extended, then verified-before-not, then id — total and stable.

    `platform` keeps one shelf's rows only; the idf stays the whole catalog's, so a row scores the
    same scoped or not. `keep` (the `added` window, `added_keep`) works the same way: it drops rows,
    never rescores them, and a routed parent rides in only if it passes it too.
    """
    scored = _ranked(query, cat, platform, keep)
    return scored[:max(limit, 0)], len(scored)


def _ranked(query: str, cat: Catalog, platform: str | None,
            keep: Callable[[dict], bool] | None) -> list[tuple[dict, float]]:
    """Every row `search` admits, best first."""
    focus = provider_focus(query, cat)
    if focus is not None:
        named, rest = focus
        # No routed row: the caller chose the provider, and "let treg choose" is not that.
        scored = [r for r in _scored(rest, cat, platform, keep, loose=named) if r[0].get("kind") != "routed"]
        top = max((s for _, s in scored), default=0.0)
        if any(ep["provider"] in named for ep, _ in scored):
            # The named provider's rows first, each still in its own relevance order.
            scored = [(ep, round(s + top + 1, 4)) if ep["provider"] in named else (ep, s) for ep, s in scored]
            scored.sort(key=_search_order)
            return scored
    scored = _scored(query, cat, platform, keep)
    scored = [r for r in with_routed_parents(scored, cat)
              if (not platform or r[0]["platform"] == platform) and (keep is None or keep(r[0]))]
    scored.sort(key=_search_order)
    return scored


def _search_order(row: tuple[dict, float]):
    return (-row[1], row[0]["tier"] != "core", not row[0]["verified"], row[0]["id"])


def _scored(query: str, cat: Catalog, platform: str | None, keep: Callable[[dict], bool] | None,
            loose: set[str] = frozenset()) -> list[tuple[dict, float]]:
    """Every row the admission gate lets in for `query`, with its score, unsorted. A row of a
    provider in `loose` needs only one of the words, matched by stem too: the query named it, so
    its few rows are already the shortlist. Every other row is admitted and scored as always."""
    m = _match(query, cat)
    if m is None:
        return []
    stemmed = _match(query, cat, stems=True) if loose else None
    scored: list[tuple[dict, float]] = []
    for n, (ep, _) in enumerate(m[1]):
        if platform and ep["platform"] != platform:
            continue
        if keep is not None and not keep(ep):
            continue
        _, _, best, idf, required, need = stemmed if stemmed and ep["provider"] in loose else m
        per_tok = best[n]
        if sum(1 for i in required if per_tok[i]) < (1 if stemmed and ep["provider"] in loose else need):
            continue
        scored.append((ep, round(sum(w * idf[i] for i, w in enumerate(per_tok)), 4)))
    return scored


def _provider_label(provider: str) -> str:
    return provider


def provider_label(provider: str) -> str:
    """A provider's display name ("pdl" -> "People Data Labs"), or its id when none is configured."""
    return _provider_label(provider)


def configure_provider_labels(label: Callable[[str], str]) -> None:
    """Composition seam (`bootstrap`): a provider's display name ("pdl" -> "People Data Labs"),
    read from the provider registry, which this domain does not import. Unconfigured, a provider is
    named by its id alone."""
    global _provider_label
    _provider_label = label


def provider_phrases(cat: Catalog) -> list[tuple[tuple[str, ...], str]]:
    """Every way a query names a provider, as search tokens, longest first: its id ("pdl",
    "brightdata") and its display name whole ("people data labs", "you com" for You.com, "context
    dev" for Context.dev: the domain is part of the name, and "you" or "context" alone is a word). A
    phrase that is a platform's name ("tiktok", "google ads") names the platform instead; one made
    only of short or function words ("x", "you") names nothing."""
    cached = cat._provider_phrases
    if cached is not None:
        return cached
    platform_words = {tuple(_tokens(w)) for slug, p in cat.platforms.items()
                      for w in (slug.replace("-", " "), p.get("label", ""))}
    by_phrase: dict[tuple[str, ...], str] = {}
    for prov in sorted({ep["provider"] for ep in cat.endpoints} - {"treg"}):
        for name in (prov, _provider_label(prov)):
            phrase = tuple(_tokens(name))
            if (phrase and phrase not in platform_words
                    and any(t not in _STOPWORDS and len(t) >= 3 for t in phrase)):
                by_phrase.setdefault(phrase, prov)
    cached = sorted(by_phrase.items(), key=lambda t: (-len(t[0]), t[0]))
    object.__setattr__(cat, "_provider_phrases", cached)   # frozen dataclass, deliberate
    return cached


def provider_focus(query: str, cat: Catalog) -> tuple[set[str], str] | None:
    """`(providers, the rest of the query)` when the query names a provider AND says what it
    wants from it ("exa search", "people data labs company enrichment"); None for a bare name or
    no name. The rest is the query without the name, so the name's own words ("people" in People
    Data Labs) cannot pull the search toward another job. Names are matched before function words
    are dropped, so "you.com" is still a name."""
    tokens = _tokens(query)
    named: set[str] = set()
    covered: set[int] = set()
    i = 0
    while i < len(tokens):
        for phrase, prov in provider_phrases(cat):
            if tuple(tokens[i:i + len(phrase)]) == phrase:
                named.add(prov)
                covered.update(range(i, i + len(phrase)))
                i += len(phrase)
                break
        else:
            i += 1
    rest = [t for j, t in enumerate(tokens) if j not in covered and t not in _STOPWORDS and len(t) > 1]
    if not named or not rest:
        return None
    return _reaches(cat, frozenset(named), " ".join(rest))


def _reaches(cat: Catalog, named: frozenset[str], rest: str) -> tuple[set[str], str] | None:
    """The focus, where one of the named providers' rows matches a word of the rest (by stem too);
    else None, and the query reads as typed: "does perplexity mention my brand" is about the AI
    engine, and no Perplexity row says "brand". The one decision word search and the judged
    answer share, cached per Catalog."""
    cache = cat._provider_focus
    if cache is None:
        cache = {}
        object.__setattr__(cat, "_provider_focus", cache)   # frozen dataclass, deliberate
    key = (named, rest)
    if key not in cache:
        m = _match(rest, cat, stems=True)
        hit = m is not None and any(ep["provider"] in named and any(per_tok)
                                    for (ep, _), per_tok in zip(m[1], m[2]))
        if len(cache) > 512:
            cache.clear()
        cache[key] = (set(named), rest) if hit else None
    return cache[key]


def led_by(query: str, cat: Catalog) -> frozenset[str]:
    """The providers whose rows lead `query`'s word-search page (empty: an ordinary page). Their
    scores carry the lead, so a page led by a provider shows no score: the number would rank them,
    not measure them."""
    focus = provider_focus(query, cat)
    return frozenset(focus[0]) if focus else frozenset()


def _short_provider_names(cat: Catalog) -> frozenset[str]:
    """The one-word provider names under `WHOLE_WORD_BELOW` letters ("exa", "pdl", "moz")."""
    return frozenset(phrase[0] for phrase, _ in provider_phrases(cat)
                     if len(phrase) == 1 and len(phrase[0]) < WHOLE_WORD_BELOW)


def with_routed_parents(scored: list[tuple[dict, float]], cat: Catalog) -> list[tuple[dict, float]]:
    """A routed parent (`treg.<capability>`) rides in whenever one of its children is in `scored`, at
    the best child's score: `find leads` matches `leadsforge.people.email.find` on the PROVIDER's
    name, and the row an agent should see first for that job is the one where treg chooses among
    every provider - which contains no word of that query. Shared by `search` and the
    judged page (`candidates` deliberately holds no routed rows), so both pages steer alike."""
    present = {ep["id"] for ep, _ in scored}
    best_child: dict[str, tuple[dict, float]] = {}
    for ep, score in scored:
        parent = routed_parent(cat, ep.get("capability")) if ep.get("kind") != "routed" else None
        if parent is not None and parent["id"] not in present:
            best_child[parent["id"]] = (parent, max(best_child.get(parent["id"], (parent, 0.0))[1], score))
    return [*scored, *best_child.values()]


def candidates(query: str, cat: Catalog, limit: int = 30, platform: str | None = None) -> list[tuple[dict, float]]:
    """Recall for a JUDGE, not an answer: every concrete endpoint that hits at least one required
    token, best lexical score first, cut at `limit`.

    `search` demands most of the rare words; that gate is what keeps a keyword page honest and it is
    also what zeroes task-shaped queries — "apple stock closing prices for last year" carries three
    words that are parameter VALUES (apple, last, year) and no catalog row will ever contain them.
    A judge that reads the task can tell a value from a capability; the gate cannot. So this pass
    admits on ONE hit and lets the judge decide, which is only safe because nothing here is shown
    without the judge's answer. Routed parents are left out: the judge scores what an endpoint DOES,
    and `with_routed_parents` puts the parent back over its children afterwards. `platform` scopes
    the recall to one shelf, as in `search`.
    """
    m = _match(query, cat)
    if m is None or limit <= 0:
        return []
    tokens, rows, best, idf, required, need = m
    scored: list[tuple[dict, float]] = []
    for (ep, _), per_tok in zip(rows, best):
        if ep.get("kind") == "routed" or not any(per_tok[i] for i in required) or (platform and ep["platform"] != platform):
            continue
        scored.append((ep, round(sum(w * idf[i] for i, w in enumerate(per_tok)), 4)))
    scored.sort(key=lambda row: (-row[1], row[0]["tier"] != "core", not row[0]["verified"], row[0]["id"]))
    return scored[:limit]


def score_extra(query: str, cat: Catalog,
                extra: list[tuple[dict, list[tuple[int, str]]]]) -> list[tuple[dict, float]]:
    """Score rows that are NOT in the catalog (a listed hub tool)
    with the SAME tokens, aliases, platform boost, idf and admission gate as `search`, so they rank
    by relevance beside catalog rows with no boost. `extra` is `[(row, haystacks)]` in the shape
    `_haystacks` produces. The idf is the catalog's: one extra row cannot move it."""
    m = _match(query, cat)
    if m is None or not extra:
        return []
    tokens, _rows, _best, idf, required, need = m
    short = _short_provider_names(cat)
    variants = [_needles([tok, *cat.aliases.get(tok, ())], whole=tok in short) for tok in tokens]
    boost = [2 if tok in cat.platforms else 1 for tok in tokens]
    out: list[tuple[dict, float]] = []
    for ep, fields in extra:
        fields = [(w, _padded(text)) for w, text in fields]
        per_tok = [b * max((w for w, text in fields if any(v in text for v in vs)), default=0)
                   for vs, b in zip(variants, boost)]
        if sum(1 for i in required if per_tok[i]) < need:
            continue
        out.append((ep, round(sum(w * idf[i] for i, w in enumerate(per_tok)), 4)))
    return out


def matches_every_word(query: str, ep: dict, cat: Catalog) -> bool:
    """Whether `ep`'s searched fields hold every word `search` scores for `query`, matched as
    `search` matches them (word starts, aliases). `search` itself admits a row that misses one
    word in three."""
    raw = _tokens(query)
    tokens = [t for t in raw if t not in _STOPWORDS and len(t) > 1] or raw
    if not tokens:
        return False
    short = _short_provider_names(cat)
    fields = [_padded(text) for _, text in _haystacks(ep, cat)]
    return all(any(v in text for text in fields
                   for v in _needles([tok, *cat.aliases.get(tok, ())], whole=tok in short))
               for tok in tokens)


def merge_by_score(primary: list[tuple[dict, float]], extra: list[tuple[dict, float]]) -> list[tuple[dict, float]]:
    """Merge a second ranked list into the first by descending score. On a tie the primary (catalog)
    rows stay first: a hub tool gets no boost."""
    out = list(primary)
    for ep, score in sorted(extra, key=lambda r: -r[1]):
        at = len(out)
        for j, (_, ps) in enumerate(out):
            if ps < score:
                at = j
                break
        out.insert(at, (ep, score))
    return out


def near_misses(query: str, cat: Catalog, limit: int = 3) -> list[dict]:
    """The rows just under the admission gate, and WHICH words they miss — for zero-result answers.

    A zero-result search already computed which endpoints matched everything but one or two words;
    throwing that away and answering with prose was the least useful thing the data allowed. The
    caller is usually an LLM: told "apollo.companies.jobs matches job, hiring, signal; misses law,
    firm", it re-queries correctly on the next call. Only meaningful when `search` returned 0."""
    m = _match(query, cat)
    if m is None:
        return []
    tokens, rows, best, idf, required, need = m
    cand = []
    for (ep, _), per_tok in zip(rows, best):
        got = sum(1 for i in required if per_tok[i])
        if 0 < got < need:
            mass = sum(idf[i] * w for i, w in enumerate(per_tok))
            cand.append((mass, ep, per_tok))
    cand.sort(key=lambda c: (-c[0], c[1]["tier"] != "core", c[1]["id"]))
    return [{
        "endpoint_id": ep["id"],
        "matches": [tokens[i] for i, w in enumerate(per_tok) if w],
        "missing": [tokens[i] for i in required if not per_tok[i]],
    } for _, ep, per_tok in cand[:max(limit, 0)]]


# The ceiling on how many equal-scoring rows the evidence sort may consider. Scoring is token
# containment over three fields, so ties are the NORM, not the exception. A bare platform word ties
# hundreds of rows, and taking the whole group would put a huge `IN` clause behind every search on
# an OPEN, unauthenticated route, so the group is taken whole up to this ceiling and the caller is
# TOLD when it was not (see `rank_band`).
RERANK_BAND = 250


def rank_band(query: str, cat: Catalog, limit: int, platform: str | None = None,
              keep: Callable[[dict], bool] | None = None) -> tuple[list[tuple[dict, float]], int, bool]:
    """`(rows, total_matches, tie_truncated)` — the candidates the evidence sort gets to reorder.

    Takes `limit` rows, then keeps taking while the score stays equal to the last one kept: a cut
    made *inside* a group of equally relevant rows is the arbitrary cut, and reranking a slice that
    already dropped the best-measured row cannot put it back. `tie_truncated` is true when the group
    ran past `RERANK_BAND` and the evidence therefore did not get to see all of it.
    """
    ranked = _ranked(query, cat, platform, keep)
    rows, total = ranked[:max(limit, 0)], len(ranked)
    if not rows or len(rows) >= total:
        return rows, total, False
    # One row PAST the ceiling, so "was the group actually cut?" is observed rather than inferred.
    # The ceiling bounds the EXTRA rows the tie sweep pulls in; it must never return fewer than the
    # caller asked for.
    ceiling = max(limit, RERANK_BAND)
    edge = rows[-1][1]
    group = [r for r in ranked[:ceiling + 1] if r[1] >= edge]
    kept = group[:ceiling]
    return kept, total, len(group) > len(kept)


# Two optional search options, the same on every surface (catalog.md "`added`"): a window of the
# last N days and a newest-first sort. Without them search is exactly what it was.
ADDED_DAYS_MAX = 365        # a longer window is capped here and the answer says so
SORTS = ("best", "newest")  # best match is the default sort


class AddedOptionError(ValueError):
    """A search option the caller must fix (a window below one day, an unknown sort)."""


@dataclass(frozen=True)
class AddedOptions:
    days: int | None = None      # the window actually applied, after the cap
    newest: bool = False
    capped: bool = False         # the caller asked for more than ADDED_DAYS_MAX

    @property
    def active(self) -> bool:
        return self.days is not None or self.newest


def added_options(days: int | None, sort: str | None) -> AddedOptions:
    """Read the two options. Below one day is the caller's error; above the maximum is capped."""
    sort = (sort or "best").strip().lower()
    if sort not in SORTS:
        raise AddedOptionError(f"sort must be one of {', '.join(SORTS)}, not {sort!r}")
    if days is not None and days < 1:
        raise AddedOptionError("added_within_days must be at least 1")
    capped = days is not None and days > ADDED_DAYS_MAX
    return AddedOptions(days=min(days, ADDED_DAYS_MAX) if days is not None else None,
                        newest=sort == "newest", capped=capped)


def utc_today() -> date:
    return datetime.now(UTC).date()


def added_keep(opts: AddedOptions) -> Callable[[dict], bool] | None:
    """The row filter for an active option set: a row with an `added` day inside the window (today,
    UTC, and the N days before it). A routed row has no `added`: a `treg.<capability>` row is a
    choice among tools, not a tool that arrived on a day, so new-tool lists hold concrete tools
    only. None when no option is active, so the ranker runs exactly as before."""
    if not opts.active:
        return None
    if opts.days is None:
        return lambda ep: bool(ep.get("added"))
    since = (utc_today() - timedelta(days=opts.days)).isoformat()
    return lambda ep: bool(ep.get("added")) and str(ep["added"]) >= since


def both(keep: Callable[[dict], bool] | None, only: Callable[[dict], bool] | None) -> Callable[[dict], bool] | None:
    """A row filter keeping what each of the two keeps; either may be None, meaning every row."""
    if keep is None or only is None:
        return keep or only
    return lambda ep: keep(ep) and only(ep)


def newest_first(rows: list[tuple[dict, float]]) -> list[tuple[dict, float]]:
    """Newest `added` first; a stable sort, so one day's tools keep the order they came in."""
    return sorted(rows, key=lambda row: str(row[0].get("added") or ""), reverse=True)


def added_rows(query: str, cat: Catalog, opts: AddedOptions,
               only: Callable[[dict], bool] | None = None) -> tuple[list[tuple[dict, float]], int]:
    """Every row an active option set admits (and `only`, when given, keeps), best match first
    (newest first with no words or with `newest`): the whole match set, not a band, because a
    newest-first page must see the newest match wherever it ranked."""
    keep = both(added_keep(opts), only)
    if query.strip():
        rows, total = search(query, cat, len(cat.endpoints), keep=keep)
    else:
        rows = [(ep, 0.0) for ep in cat.endpoints if keep(ep) and not paused(ep)]
        total = len(rows)
    return (newest_first(rows) if opts.newest or not query.strip() else rows), total


def rerank(rows: list[tuple[dict, float]], stats: dict[str, dict],
           cat: Catalog | None = None) -> list[tuple[dict, float]]:
    """Re-order equal-scoring rows by what treg has MEASURED, then by price.

    Relevance still decides first — a cheap reliable endpoint that doesn't do the job is not the
    answer. But below that, treg is the only party that can rank on evidence, and until this existed
    it collected WORKS/SPEED/COST and then spent none of it at the step where the agent actually
    chooses. `catalog_search "ad library"` returned seven tikhub rows — one of them uncallable — and
    dropped `scrapecreators…ad-library-search`, which is cheaper and had answered 16 of 16.

    Buckets, not a formula: an ok_rate and a price are different units, and a weighted sum of the two
    is a number nobody can predict or argue with. Unmeasured sits ABOVE measured-poor and below
    measured-good — a new endpoint is an unknown, not a suspect.
    """
    from ...config import get_settings
    tiers = get_settings().ranking_tier_map

    def callable_(ep: dict) -> bool:
        return cat.platform_eligible(ep) if cat else True

    def quality(ep: dict) -> int:
        tier = tiers.get(ep.get("capability") or "", {}).get(ep.get("provider") or "")
        return 0 if tier == "good" else 2 if tier == "bad" else 1

    def price(ep: dict) -> float:
        cost = cat.cost_view(ep.get("cost"), ep.get("provider")) if cat else ep.get("cost")
        usd = cat.advertised_usd(cost) if cat else None
        usd = usd if usd is not None else (cost or {}).get("usd")
        return float(usd) if isinstance(usd, (int, float)) else float("inf")

    # Evidence outranks curation — a core row that has never once answered is not the better
    # suggestion — but curation outranks PRICE. `core` is the hand-picked route for a job and
    # `extended` the bulk-ingested long tail, so letting a tenth of a cent promote the long tail
    # over the curated answer trades relevance for change: "tiktok comments" would lead with
    # douyin danmaku because it is cheap.
    return sorted(rows, key=lambda row: (
        -row[1], not callable_(row[0]), quality(row[0]), reliability_band(stats.get(row[0]["id"])),
        row[0]["tier"] != "core", price(row[0]), not row[0]["verified"], row[0]["id"]))


def reliability_band(observed: dict | None) -> int:
    rate = (observed or {}).get("ok_rate")
    if rate is None:
        return 2
    if rate == 0:
        return 5
    n = (observed or {}).get("decided") or (observed or {}).get("samples") or 0
    low, high = _wilson(rate, n)
    if low >= 0.9:
        return 0
    if low >= 0.8:
        return 1
    if high >= 0.8:
        return 2
    return 3 if rate >= 0.6 else 4


def _wilson(rate: float, n: int, z: float = 1.96) -> tuple[float, float]:
    if n <= 0:
        return rate, rate
    centre = rate + z * z / (2 * n)
    margin = z * math.sqrt(rate * (1 - rate) / n + z * z / (4 * n * n))
    scale = 1 + z * z / n
    return (centre - margin) / scale, (centre + margin) / scale



def _placeholder(spec: dict):
    example = spec.get("example")
    if example not in (None, ""):
        # Keep structured examples structured until the wire encoder sees them: str() here would
        # give Python repr (`['US']`, `True`) before the JSON/comma metadata could choose.
        return example
    declared = spec.get("type")
    return f"<{declared if isinstance(declared, str) and declared else 'value'}>"


def wire_value(value) -> str:
    """One scalar query value in its canonical HTTP spelling, shared by MCP and command hints."""
    if isinstance(value, bool):      # before int — bool IS an int in Python
        return "true" if value else "false"
    if isinstance(value, (dict, list, tuple)):
        return json.dumps(value, separators=(",", ":"), ensure_ascii=False)
    return str(value)


def query_values(ep: dict | None, name: str, value) -> list[str]:
    """Encode one structured query value according to the endpoint's declared wire contract.

    A Python/MCP list does not identify an HTTP representation: Meta expects one JSON array, while
    ordinary repeated keys remain useful for team tools and catalog endpoints. An endpoint may
    declare one exceptional encoding when all its array parameters share that contract; absence
    preserves the established repeated-key behavior.
    """
    if not isinstance(value, (list, tuple)):
        return [wire_value(value)]
    inp = (ep or {}).get("input") or {}
    encoding = inp.get("queryArrayEncoding") or "repeated"
    if encoding == "json":
        return [wire_value(value)]
    if encoding == "comma":
        return [",".join(wire_value(item) for item in value if item is not None)]
    return [wire_value(item) for item in value if item is not None]


def _required_examples(params, authorization_method: str = "") -> dict:
    """Required params only, valued by their documented example (else a typed placeholder). Optional
    params are omitted — the template is the SHORTEST call that works, not a parameter reference."""
    if not isinstance(params, dict):
        return {}
    return {k: _placeholder(v) for k, v in params.items()
            if isinstance(v, dict) and v.get("required")
            and (not v.get("authorization_methods")
                 or authorization_method in v["authorization_methods"])}


def unflatten_dotted(flat: dict) -> dict:
    """Expand dotted catalog keys into nested JSON objects.

    Schema fields like `params.domain` describe a nested wire body. When both a parent
    key (`params`, typically an object placeholder) and dotted children exist, the
    children win — the parent placeholder is not emitted. Query parameters keep their
    literal dotted names; only JSON bodies go through this helper.
    """
    if not isinstance(flat, dict):
        return flat
    dotted = [(k, v) for k, v in flat.items() if isinstance(k, str) and "." in k]
    if not dotted:
        return flat
    parents = {k.split(".", 1)[0] for k, _ in dotted}
    nested = {
        k: v for k, v in flat.items()
        if k not in parents and not (isinstance(k, str) and "." in k)
    }
    for key, value in dotted:
        cursor = nested
        *heads, tail = key.split(".")
        for part in heads:
            nxt = cursor.get(part)
            if not isinstance(nxt, dict):
                nxt = {}
                cursor[part] = nxt
            cursor = nxt
        cursor[tail] = value
    return nested


@dataclass(frozen=True)
class CallTemplateParts:
    method: str
    authorization_method: str
    path_params: dict
    query_params: dict
    body: Any
    body_type: str | None
    files: dict


def call_template_parts(
    ep: dict, your_values: dict | None = None, *, merge_path_params: bool = False,
) -> CallTemplateParts:
    inp = ep.get("input") or {}
    test = ep.get("test_request") or {}
    methods = tuple(ep.get("authorization_methods") or ())
    auth = str(ep.get("authorization_method") or (methods[0] if methods else ""))
    path_params = _required_examples(inp.get("pathParams"), auth) | (test.get("pathParams") or {})
    query_params = _required_examples(inp.get("queryParams"), auth) | (test.get("queryParams") or {})
    if merge_path_params:
        path_params, query_params = {}, path_params | query_params

    body = test.get("body")
    if body is None:
        body = _required_examples(inp.get("body"), auth) or None
    if your_values:
        body_values = {}
        slots = {
            "pathParams": query_params if merge_path_params else path_params,
            "queryParams": query_params,
            "body": body_values,
        }
        for dotted, value in your_values.items():
            slot, _, name = dotted.partition(".")
            if slot in slots:
                slots[slot][name] = value
        if body_values:
            body = {**(body or {}), **body_values}

    return CallTemplateParts(
        method=ep["method"],
        authorization_method=auth if len(methods) <= 1 else "",
        path_params=path_params,
        query_params=query_params,
        body=body,
        body_type=test.get("bodyType") or inp.get("bodyType"),
        files=test.get("files") or {},
    )


def zero_price(ep: dict) -> bool:
    """Whether a direct row's own catalog price is $0 (`cost.type: free`)."""
    return ep.get("kind") != "routed" and (ep.get("cost") or {}).get("type") == "free"


def zero_price_children(ep: dict) -> tuple[str, ...]:
    """The children of a routed `ep` priced at $0; empty for any other row."""
    by_id = load().by_id
    return tuple(i for i in ep.get("routed_children") or () if i in by_id and zero_price(by_id[i]))


def zero_price_example(ep: dict) -> dict:
    """`ep` with an example request its children priced at $0 can serve: a routed row's own example may
    name an identity only a paid child takes."""
    adapters = [a for i in zero_price_children(ep) if (a := load().adapters.get(i)) is not None]
    body = (ep.get("test_request") or {}).get("body") or {}
    if any(set(accepted) <= body.keys() for a in adapters for accepted in a.accepts):
        return ep
    example = next((a.test_identity for a in adapters if a.test_identity), None)
    return {**ep, "test_request": {"body": dict(example)}} if example else ep


def call_template(ep: dict, variant: str = "") -> str:
    """A paste-ready `treg call …` line for this endpoint, or for its call `variant` (`<id>:free`).

    Values come from `test_request` first — that request was actually run against the live API on the
    verification date, so the line is known-good rather than merely well-shaped.

    The target is the ENDPOINT ID, not `<provider> <path>`: the id form works with no registered
    tool (the server walks the marketplace credential ladder), and path `{placeholders}` ride as
    `--query` params the server substitutes — so the line is copy-paste-true for everyone.
    """
    template = call_template_parts(ep)
    parts = ["treg call", f"{ep['id']}:{variant}" if variant else ep["id"]]
    if template.method != "GET":
        parts += ["--method", template.method]
    if template.authorization_method:
        parts += ["--authorization-method", template.authorization_method]
    # Path params first (the server folds them into the path), then query params proper.
    for name, value in template.path_params.items():
        parts += ["--query", shlex.quote(f"{name}={wire_value(value)}")]
    for name, value in template.query_params.items():
        for encoded in query_values(ep, name, value):
            # Quote the COMPLETE argv token, not just its value. `name=['US']` lost its inner
            # quotes after shell parsing and became either an unmatched glob (zsh) or `[US]`;
            # `name=two words` split into two arguments. shlex.quote makes the printed command the
            # same request the structured MCP path sends.
            parts += ["--query", shlex.quote(f"{name}={encoded}")]

    body = template.body
    # `is not None`, not truthiness: `body: {}` is a real stored test request — a POST that takes no
    # arguments but still requires a JSON body — and dropping `--data '{}'` from the line hands the
    # reader a command that differs from the one that was tested, on handlers that reject an empty
    # body outright.
    # treg can faithfully relay a caller-supplied GET body, but generated shell commands never add
    # one: too many clients/proxies silently discard it. The stored test request can still preserve
    # the provider's unusual verification contract without printing a misleading paste-ready line.
    if body is not None and template.method != "GET":
        # Catalog schemas flatten nested JSON as dotted keys (`params.domain`). MCP callers
        # nest the object themselves; the paste-ready command must do the same expansion so
        # `--data` is a valid wire body rather than a flat object Serpstat (and JSON-RPC)
        # reject.
        if isinstance(body, dict):
            body = unflatten_dotted(body)
        parts += ["--data", shlex.quote(json.dumps(
            body, separators=(",", ":"), ensure_ascii=False))]
    return " ".join(parts)


def provider_auth_hint(ep: dict, *, own_credential_action: str = "") -> str:
    from ...config import get_settings

    if ep.get("platform_auth") == "anonymous":
        return "no provider key required"
    if ep.get("status"):
        return f"endpoint is {ep['status']}"
    if ep.get("kind") == "routed":
        return "key injected server-side for the selected provider"
    provider = ep["provider"]
    settings = get_settings()
    if load().platform_eligible(ep) and settings.platform_key_for(provider):
        account = ep.get("platform_account")
        if not account or any(slot.slot == account for slot in settings.platform_slots(provider)):
            return "key injected server-side"
    hint = f"requires your own connected {provider} credential"
    return f"{hint} - {own_credential_action}" if own_credential_action else hint


def overflow_billing_hint(provider: str, fields: dict) -> str | None:
    via = fields.get("overflow_via")
    price = fields.get("overflow_price_usd")
    unit = fields.get("overflow_price_unit")
    if not via or price is None or not unit:
        return None
    return (
        f"when treg's own {provider} account is out this may be served through the "
        f"overflow relay ({via}) and bill ${price:g} per {unit} instead "
        "of the direct price; the answer says so (X-Treg-Served-Via / served_via)"
    )


def _input_hint(ep: dict) -> str:
    """The one thing a stamped example can't show from method+path: what to send."""
    inp = ep.get("input") or {}
    note = (inp.get("note") or "").strip()
    required: list[str] = []
    for where in ("pathParams", "queryParams", "body"):
        params = inp.get(where)
        if isinstance(params, dict):
            required += [k for k, v in params.items() if isinstance(v, dict) and v.get("required")]
    bits = []
    if required:
        bits.append("required: " + ", ".join(required))
    if note:
        bits.append(note)
    return "; ".join(bits)


def tool_examples(service: str) -> list[dict]:
    """Catalog knowledge in the shape `Tool.examples` already uses — `{method, path, note}`.

    Only VERIFIED core endpoints: a tool's examples are a promise that the call works, and the
    catalog's `verified` date is the only evidence we have that it does.
    """
    out = []
    for ep in load().for_provider(service):
        if ep["tier"] != "core" or not ep["verified"] or not ep["path"]:
            continue
        note = ep["summary"] or ep["id"]
        hint = _input_hint(ep)
        if hint:
            note = f"{note}. {hint}"
        if ep["capability"]:
            note = f"{note} [capability: {ep['capability']}]"
        out.append({"method": ep["method"], "path": ep["path"], "note": note})
    return out


_HEADLINE: tuple[Catalog, tuple[str, str]] | None = None


def headline_counts(cat: Catalog) -> tuple[str, str]:
    """The two numbers every agent-facing surface quotes, taken from the loaded catalog instead of
    typed by hand: direct (non-routed) endpoints rounded DOWN to the hundred and the providers
    behind them rounded DOWN to the ten, each with a trailing "+". Rounded down, a copy generated
    earlier still tells the truth while the catalog grows."""
    global _HEADLINE
    if _HEADLINE is not None and _HEADLINE[0] is cat:
        return _HEADLINE[1]
    direct = [e for e in cat.by_id.values() if e.get("kind") != "routed"]
    providers = {e.get("provider") for e in direct if e.get("provider")}
    counts = f"{len(direct) // 100 * 100:,}+", f"{len(providers) // 10 * 10:,}+"
    _HEADLINE = cat, counts
    return counts


def empty_is_failure(endpoint_id: str) -> bool:
    """True when this endpoint's capability contract counts an empty 2xx as a failure."""
    cat = load()
    cap = (cat.by_id.get(endpoint_id) or {}).get("capability")
    contract = cat.contracts.get(cap) if cap else None
    return bool(contract is not None and contract.empty_is_failure)
