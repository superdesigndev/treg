"""Published route rules: a provider order for one segment of one capability's routed calls.

A rule set is one versioned document an operator publishes; `application/call/route_rules.py`
reads it. A rule names a capability, a `match` over the segment values a call event records in
`input_meta` (plus `input_type`, the identity variant), and an `order` of providers asked first.
It reorders: every other candidate still follows in the contract's order, unless `max_hops` ends
the walk after that many providers were asked. A rule with a `variant` applies only to calls that
ask for that route variant (`<endpoint_id>:pro`); its `verify` runs the contract's check as
`X-Treg-Route-Verify` would.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any

MAX_BYTES = 262144
MAX_RULES = 200
MAX_RULES_PER_CAPABILITY = 50
MAX_HOPS = 50
_MAX_INT = 2147483647
_NAME = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
_KEY = re.compile(r"^[a-z][a-z0-9_]{0,39}$")
_VALUE_MAX = 100
_FIELDS = frozenset({"id", "capability", "match", "order", "reason", "max_hops", "variant", "verify"})
# Route variants a caller may ask for (`call_variant.ROUTE_VARIANTS`); a rule without one is the default order.
VARIANTS = ("pro", "flash")
# A variant's old name, read as the new one until no published rule set still writes it.
_RENAMED = {"max": "pro"}
# `X-Treg-Route-Verify` values a rule may set: the contract's check, strict, or its name check.
VERIFY = ("true", "strict", "name")


@dataclass(frozen=True)
class Rule:
    id: str
    capability: str
    match: tuple[tuple[str, str], ...]
    order: tuple[str, ...]
    max_hops: int | None = None
    variant: str | None = None
    verify: str | None = None


@dataclass(frozen=True)
class RuleSet:
    version: int
    enabled: bool
    rules: tuple[Rule, ...]
    canonical: str


def _object(pairs):
    out = {}
    for key, value in pairs:
        if key in out:
            raise ValueError("duplicate field")
        out[key] = value
    return out


def _text(value, *, pattern: re.Pattern | None = None, limit: int = _VALUE_MAX) -> bool:
    return (isinstance(value, str) and 0 < len(value) <= limit and value == value.strip()
            and (pattern is None or bool(pattern.fullmatch(value))))


def parse(raw: str) -> RuleSet:
    """The published envelope `{version, config}`; anything unexpected raises ValueError."""
    if not isinstance(raw, str) or len(raw.encode("utf-8")) > MAX_BYTES:
        raise ValueError("invalid rule set size")
    data = json.loads(raw, object_pairs_hook=_object)
    if not isinstance(data, dict) or set(data) != {"version", "config"}:
        raise ValueError("invalid envelope")
    version = data["version"]
    if type(version) is not int or not 0 < version <= _MAX_INT:
        raise ValueError("invalid version")
    config = data["config"]
    if (not isinstance(config, dict) or set(config) != {"schema_version", "enabled", "rules"}
            or type(config["schema_version"]) is not int or config["schema_version"] != 1
            or type(config["enabled"]) is not bool or not isinstance(config["rules"], list)
            or len(config["rules"]) > MAX_RULES):
        raise ValueError("invalid configuration")
    rules, ids, per_capability = [], set(), {}
    for raw_rule in config["rules"]:
        if not isinstance(raw_rule, dict) or set(raw_rule) - _FIELDS \
                or not {"id", "capability", "match", "order"} <= set(raw_rule):
            raise ValueError("invalid rule")
        rid, cap, match, order = (raw_rule[k] for k in ("id", "capability", "match", "order"))
        if not _text(rid, pattern=_NAME) or rid in ids:
            raise ValueError("invalid or duplicate rule id")
        if not _text(cap, pattern=_NAME):
            raise ValueError(f"rule {rid}: invalid capability")
        if "reason" in raw_rule and not _text(raw_rule["reason"], limit=500):
            raise ValueError(f"rule {rid}: invalid reason")
        if (not isinstance(match, dict) or not match
                or any(not _text(k, pattern=_KEY) or not _text(v) for k, v in match.items())):
            raise ValueError(f"rule {rid}: match maps segment keys to non-empty strings")
        if (not isinstance(order, list) or not order or len(order) != len(set(order))
                or any(not _text(p, pattern=_NAME) for p in order)):
            raise ValueError(f"rule {rid}: order lists distinct lowercase provider names")
        max_hops = raw_rule.get("max_hops")
        if "max_hops" in raw_rule and (type(max_hops) is not int or not 1 <= max_hops <= MAX_HOPS):
            raise ValueError(f"rule {rid}: max_hops is a whole number from 1 to {MAX_HOPS}")
        variant = raw_rule.get("variant")
        variant = _RENAMED.get(variant, variant) if isinstance(variant, str) else variant
        if "variant" in raw_rule and variant not in VARIANTS:
            raise ValueError(f"rule {rid}: variant is one of {', '.join(VARIANTS)}")
        verify = raw_rule.get("verify")
        if "verify" in raw_rule and verify not in VERIFY:
            raise ValueError(f"rule {rid}: verify is one of {', '.join(VERIFY)}")
        if "verify" in raw_rule and "variant" not in raw_rule:
            # A default call never runs a rule's check; only a route variant adds one.
            raise ValueError(f"rule {rid}: verify needs a variant")
        per_capability[(cap, variant)] = per_capability.get((cap, variant), 0) + 1
        if per_capability[(cap, variant)] > MAX_RULES_PER_CAPABILITY:
            raise ValueError(f"capability {cap}: too many rules")
        ids.add(rid)
        rules.append(Rule(rid, cap, tuple(sorted(match.items())), tuple(order), max_hops, variant, verify))
    canonical = json.dumps(config, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return RuleSet(version, config["enabled"], tuple(rules), canonical)


def check_against(rules: RuleSet, contracts: dict, servers_of, segment_checks_of) -> None:
    """Every rule can take effect: it names a routed contract, segment values that contract's calls
    can record (`segment_checks_of(contract)`: key -> a test of one value), and providers whose
    routed endpoint can serve the matched identity variant (`servers_of(capability, input_type)`,
    input_type None for any). Each lookup runs once per capability and variant."""
    servers: dict[tuple[str, str | None], set[str]] = {}
    checks: dict[str, dict] = {}
    for rule in rules.rules:
        contract = contracts.get(rule.capability)
        if contract is None:
            raise ValueError(f"rule {rule.id}: no contract {rule.capability}")
        if rule.capability not in checks:
            checks[rule.capability] = segment_checks_of(contract)
        for key, value in rule.match:
            test = checks[rule.capability].get(key)
            if test is None:
                raise ValueError(f"rule {rule.id}: {rule.capability} records no {key}")
            if not test(value):
                raise ValueError(f"rule {rule.id}: {rule.capability} never records {key}={value}")
        variant = dict(rule.match).get("input_type")
        for key in {(rule.capability, None), (rule.capability, variant)} - set(servers):
            servers[key] = set(servers_of(*key))
        if not servers[(rule.capability, None)]:
            raise ValueError(f"rule {rule.id}: {rule.capability} is not routed")
        if rule.verify is not None:
            check = contract.check_name if rule.verify == "name" else contract.check
            if check is None or (rule.verify == "strict" and not check.reject):
                raise ValueError(f"rule {rule.id}: {rule.capability} has no check for verify {rule.verify}")
        serving = servers[(rule.capability, variant)]
        if missing := [p for p in rule.order if p not in serving]:
            on = f" for {variant}" if variant else ""
            raise ValueError(f"rule {rule.id}: {', '.join(missing)} cannot serve routed {rule.capability}{on}")


def match(rules: RuleSet | None, capability: str, segment: dict[str, Any],
          variant: str | None = None) -> Rule | None:
    """The rule for this call among the rules of its route `variant` (None: the default rules):
    the one matching the most keys, then the earliest listed."""
    if rules is None or not rules.enabled:
        return None
    best: Rule | None = None
    for rule in rules.rules:
        if (rule.capability != capability or rule.variant != variant
                or any(segment.get(k) != v for k, v in rule.match)):
            continue
        if best is None or len(rule.match) > len(best.match):
            best = rule
    return best
