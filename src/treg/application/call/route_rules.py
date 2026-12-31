"""The published route rule set, read from the shared Redis store into one worker snapshot.

A plan never waits for Redis: it uses the snapshot the worker holds, and one past the refresh
interval starts a single background refresh. A cold worker plans in the YAML order until its first
read lands. Every failure keeps the last valid set: transport failure, invalid data, a rule that
cannot take effect, a lower version or different content at the same version. A healthy missing
key means no published rules. An unchanged value is not parsed or checked again.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from dataclasses import dataclass

from ... import call_variant
from ...config import get_settings
from ...domain.catalog import store as catalog_store
from ...domain.catalog.routing import rules as route_rules
from ...domain.catalog.routing.contracts import adapter_accepts, canonical_identity
from ...infra import kv
from .. import call_events

_READ_TIMEOUT_S = 0.2
_LOG_INTERVAL_S = 60
_clock = time.monotonic
log = logging.getLogger("treg.route_rules")


def _emit(event: str, *, level: int = logging.INFO, **fields) -> None:
    try:
        log.log(level, "%s %s", event, json.dumps({"worker_pid": os.getpid(), **fields},
                                                 separators=(",", ":")))
    except Exception:  # noqa: BLE001 - observability cannot change a routing decision
        pass


def _store():
    return kv.store()


def _servers_of(capability: str, input_type: str | None) -> set[str]:
    """Providers a routed plan for this capability can ask: its routed endpoint's children, and of
    those, for an identity variant, the ones whose adapter accepts some call recorded as it (the
    widest such call, after the contract's derivations)."""
    cat = catalog_store.load()
    contract = cat.contracts.get(capability)
    identity = None
    if input_type is not None:
        fields = call_events.recorded_variants(contract).get(input_type) if contract else None
        if fields is None:
            return set()
        identity, _ = canonical_identity(contract, fields)
    out = set()
    for e in cat.for_capability(capability):
        if e.get("kind") != "routed":
            continue
        for child in e.get("routed_children") or ():
            ad = cat.adapters.get(child)
            if child not in cat.by_id or ad is None:
                continue
            if identity is None or adapter_accepts(ad, identity) is not None:
                out.add(cat.by_id[child]["provider"])
    return out


@dataclass(frozen=True)
class Decision:
    """What the published set says about one call: the version this worker holds (0: none
    published) and the rule that matched, if any."""
    version: int
    rule: route_rules.Rule | None


class Reader:
    def __init__(self) -> None:
        self.snapshot: route_rules.RuleSet | None = None
        self.observed = False   # a read has landed: no snapshot then means none published
        self.last_raw: str | None = None
        self.last_catalog: object | None = None
        self.next_refresh = 0.0
        self.task: asyncio.Task | None = None
        self.next_failure_log = 0.0
        self.suppressed_failure_logs = 0

    def _failed(self, reason: str) -> None:
        if _clock() < self.next_failure_log:
            self.suppressed_failure_logs += 1
            return
        _emit("route_rules_config_unavailable", level=logging.WARNING, reason=reason,
              action="retain_previous" if self.snapshot else "yaml_order",
              rules_version=self.snapshot.version if self.snapshot else 0,
              suppressed_since_last_log=self.suppressed_failure_logs)
        self.suppressed_failure_logs = 0
        self.next_failure_log = _clock() + _LOG_INTERVAL_S

    async def _refresh(self) -> bool:
        """Whether the shared store was read, and `snapshot` is what it holds."""
        try:
            async with asyncio.timeout(_READ_TIMEOUT_S):
                raw = await _store().read_route_rules()
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - any read fault reads as unavailable
            raw = kv.FlowControlReadFailure.UNAVAILABLE
        if raw is kv.FlowControlReadFailure.UNAVAILABLE:
            self._failed("redis_unavailable")
            return False
        if raw is kv.FlowControlReadFailure.INVALID:
            self._failed("invalid_config")
            return False
        if raw is None:
            if self.snapshot is not None or not self.observed:
                _emit("route_rules_version_observed", rules_version=0)
            self.snapshot, self.observed, self.last_raw = None, True, None
            return True
        cat = catalog_store.load()
        if raw == self.last_raw and cat is self.last_catalog:
            return True
        try:
            parsed = route_rules.parse(raw)
            route_rules.check_against(parsed, cat.contracts, _servers_of, call_events.segment_checks)
        except (ValueError, TypeError, RecursionError, OverflowError):
            self._failed("invalid_config")
            return False
        current = self.snapshot
        if current is not None and (parsed.version < current.version or (
                parsed.version == current.version and parsed.canonical != current.canonical)):
            self._failed("version_conflict")
            return False
        self.last_raw, self.last_catalog, self.observed = raw, cat, True
        if current is None or parsed.version > current.version:
            self.snapshot = parsed
            _emit("route_rules_version_observed", rules_version=parsed.version,
                  enabled=parsed.enabled, rules=len(parsed.rules))
        return True

    def current(self, refresh_s: float) -> tuple[bool, route_rules.RuleSet | None]:
        """(a read has landed, the snapshot), at once; a stale snapshot starts one refresh."""
        if _clock() >= self.next_refresh and (self.task is None or self.task.done()):
            self.next_refresh = _clock() + refresh_s
            self.task = asyncio.get_running_loop().create_task(self._refresh())
        return self.observed, self.snapshot


_reader = Reader()


async def warm() -> None:
    """One bounded read before a worker serves, so its first calls are planned with the published
    set rather than the YAML order. A failed read is logged and left to the next refresh."""
    if not enabled():
        return
    _reader.next_refresh = _clock() + get_settings().route_rules_refresh_s
    try:
        await _reader._refresh()
    except Exception:  # startup must not fail on rules; calls keep the YAML order
        log.warning("route rules warm-up failed", exc_info=True)


def reset() -> None:
    global _reader
    if _reader.task is not None and not _reader.task.done():
        try:
            _reader.task.cancel()
        except RuntimeError:  # its loop already closed (between isolated tests)
            pass
    _reader = Reader()


def enabled() -> bool:
    return get_settings().route_rules_enabled


async def published() -> list[dict] | None:
    """The rules in force as an operator published them, read from the shared store now; None when it cannot be read."""
    if not enabled():
        return []
    if not await _reader._refresh():
        return None
    snapshot = _reader.snapshot
    return json.loads(snapshot.canonical)["rules"] if snapshot and snapshot.enabled else []


def variant_rules(capability: str, variant: str) -> tuple[route_rules.Rule, ...]:
    """The published rules that order `capability` calls asking for `variant`; empty when rules are
    off, not read yet or disabled."""
    settings = get_settings()
    if not settings.route_rules_enabled:
        return ()
    try:
        observed, snapshot = _reader.current(settings.route_rules_refresh_s)
    except Exception:  # a catalog view must not fail on rules
        log.warning("route rules unavailable", exc_info=True)
        return ()
    if not observed or snapshot is None or not snapshot.enabled:
        return ()
    return tuple(r for r in snapshot.rules if r.capability == capability and r.variant == variant)


def has_variant(capability: str, variant: str) -> bool:
    """Whether the published set orders some `capability` calls that ask for `variant`; a call
    asking for one with no rule runs the default rules. False when off or not read yet."""
    return bool(variant_rules(capability, variant))


def _covered_inputs(rules) -> list:
    """Each rule's input type where a rule matches every call of it (`{input_type: X}` alone); None
    for a rule under no such type, so the note does not claim a whole type a narrower rule covers."""
    whole = {dict(r.match)["input_type"] for r in rules if [k for k, _ in r.match] == ["input_type"]}
    return [t if (t := dict(r.match).get("input_type")) in whole else None for r in rules]








def offer_text(capability: str, variant: str) -> tuple[str, str]:
    """What a catalog entry says `variant` gets on `capability` (note, details), from the published
    `pro` rules: what they add is what tells the two variants apart."""
    rules = variant_rules(capability, "pro")
    facts = {"verifies": [r.verify for r in rules], "hops": [r.max_hops for r in rules],
             "inputs": _covered_inputs(rules)}
    flash_checks = any(r.verify for r in variant_rules(capability, "flash"))
    return (call_variant.route_note(variant, capability, **facts, flash_checks=flash_checks),
            call_variant.route_details(variant, capability, **facts))


def offered(capability: str) -> tuple[str, ...]:
    """The route variants a catalog entry for `capability` offers beside its default call: those of
    `call_variant.offered_routes()` that run differently from it. A call with no suffix reads the
    default variant's rules and `:<variant>` its own, each falling back to the rules without a
    variant (`route.resolve_rules`), so they differ where either has a rule of its own."""
    default_reads_own = runs_own_default(capability)
    return tuple(v for v in call_variant.offered_routes() if has_variant(capability, v) or default_reads_own)


def runs_own_default(capability: str) -> bool:
    """Whether a call with no suffix on `capability` runs the default variant's own published rules,
    not the base rules."""
    return call_variant.DEFAULT_ROUTE != call_variant.BASE_ROUTE and has_variant(capability, call_variant.DEFAULT_ROUTE)


def default_text(capability: str) -> tuple[str, str] | None:
    """What a catalog entry says a call with no suffix runs on `capability` (note, details), where
    the default variant has published rules of its own; None where it runs the base rules."""
    return offer_text(capability, call_variant.DEFAULT_ROUTE) if runs_own_default(capability) else None


def search_notes(capability: str) -> dict:
    """What a search row of a routed `capability` says of its route variants: `route_default`
    (`variant`, `note`) where a call with no suffix runs the default's own rules, and
    `route_variants.<variant>.note` for each one offered, each note the short line
    `call_variant.search_line` writes from the same published `pro` rules as `offer_text`.
    Empty when the rules offer and describe nothing."""
    rules = variant_rules(capability, "pro")
    facts = {"verifies": [r.verify for r in rules], "inputs": _covered_inputs(rules),
             "flash_checks": any(r.verify for r in variant_rules(capability, "flash"))}

    def note(variant: str) -> dict:
        return {"note": call_variant.search_line(variant, capability, **facts)}

    out: dict = {}
    if runs_own_default(capability):
        out["route_default"] = {"variant": call_variant.DEFAULT_ROUTE, **note(call_variant.DEFAULT_ROUTE)}
    if variants := offered(capability):
        out["route_variants"] = {v: note(v) for v in variants}
    return out


def decide(capability: str, segment: dict, variant: str | None = None) -> Decision | None:
    """The published set's say on this routed call, among the rules of its route `variant` (None:
    the default rules); None when the feature is off or this worker has not read the set yet."""
    settings = get_settings()
    if not settings.route_rules_enabled:
        return None
    try:
        observed, snapshot = _reader.current(settings.route_rules_refresh_s)
    except Exception:  # rules only reorder; the YAML order stands
        log.warning("route rules unavailable", exc_info=True)
        return None
    if not observed:
        return None
    return Decision(snapshot.version if snapshot else 0, route_rules.match(snapshot, capability, segment, variant))
