"""Declarative settlement basis shared by request and terminal-response paths."""

from __future__ import annotations

import json
import math
import re
from typing import Any

from ..asynctasks import json_path as _path


def ceil_micro(value: float, unit_micro: int) -> int:
    raw = round(float(value) * int(unit_micro), 9)
    whole = int(raw)
    return whole + 1 if raw > whole else whole


def request_evidence(
    query_items: list[tuple[str, str]], body: bytes, *, path_names: set[str] | None = None,
) -> dict:
    """Return the provider-facing request values needed to replay a declarative price table."""
    query: dict[str, object] = {}
    for name, value in query_items:
        previous = query.get(name)
        if previous is None:
            query[name] = value
        elif isinstance(previous, list):
            previous.append(value)
        else:
            query[name] = [previous, value]
    try:
        parsed = json.loads(body) if body else {}
    except (ValueError, UnicodeDecodeError):
        parsed = {}
    path_names = path_names or set()
    path = {name: query.pop(name) for name in tuple(query) if name in path_names}
    return {"queryParams": query, "pathParams": path, "body": parsed}


def with_defaults(request: dict, input_schema: dict) -> dict:
    out = {"queryParams": dict(request.get("queryParams") or {}),
           "pathParams": dict(request.get("pathParams") or {}),
           "body": request.get("body") if isinstance(request.get("body"), dict) else {}}
    out["body"] = dict(out["body"])

    def apply(block: dict, values: dict) -> None:
        for name, spec in block.items():
            if not isinstance(spec, dict):
                continue
            if name not in values and "default" in spec:
                values[name] = spec["default"]
            if name in values and isinstance(values[name], str):
                try:
                    if spec.get("type") == "integer":
                        values[name] = int(values[name])
                    elif spec.get("type") == "number":
                        values[name] = float(values[name])
                    elif spec.get("type") == "boolean" and values[name].lower() in ("true", "false"):
                        values[name] = values[name].lower() == "true"
                except ValueError:
                    pass
            nested = spec.get("properties")
            if isinstance(nested, dict) and isinstance(values.get(name), dict):
                apply(nested, values[name])

    for location in ("queryParams", "pathParams", "body"):
        block = input_schema.get(location)
        if isinstance(block, dict):
            if isinstance(block.get("properties"), dict):
                block = block["properties"]
            apply(block, out[location])
    return out


def spec_for(input_schema: dict, dotted: str) -> dict:
    """The input field declaration behind a location-qualified dotted path (`body.input.duration`)."""
    parts = dotted.split(".")
    block = input_schema.get(parts[0]) if isinstance(input_schema, dict) else None
    if isinstance(block, dict) and isinstance(block.get("properties"), dict):
        block = block["properties"]
    spec: dict = {}
    for name in parts[1:]:
        if not isinstance(block, dict):
            return {}
        spec = block.get(name) if isinstance(block.get(name), dict) else {}
        block = spec.get("properties")
    return spec


def bounded_multiplier(value: object, spec: dict) -> float | None:
    """A `times` value the table may multiply by: a finite POSITIVE number inside the field's
    declared range, or the length of a list the field is declared to take, inside its declared item
    count. Anything else is None - the row does not price that request and the explicit
    fallback does, so a caller cannot reserve zero with `duration: 0` or bill past the validated
    ceiling with `duration: 100`. Positive holds even when the declared minimum is not: a field
    that admits a sentinel (Seedance's `-1` auto duration) has it priced by a flat row of its own,
    never multiplied."""
    if isinstance(value, list):
        declared = spec.get("type")
        if "array" not in ([declared] if isinstance(declared, str) else declared or ()):
            return None
        value, low, high = len(value), spec.get("minItems"), spec.get("maxItems")
    else:
        low, high = spec.get("min"), spec.get("max")
    if not isinstance(value, (int, float)) or isinstance(value, bool) or not math.isfinite(value):
        return None
    if value <= 0:
        return None
    if isinstance(low, (int, float)) and not isinstance(low, bool) and value < low:
        return None
    if isinstance(high, (int, float)) and not isinstance(high, bool) and value > high:
        return None
    return float(value)


def _usage_number(value: object) -> float | None:
    # A plain decimal string ("0.500") counts too.
    if isinstance(value, str) and re.fullmatch(r"\d+(?:\.\d+)?", value.strip()):
        value = float(value)
    if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) \
            and value >= 0:
        return float(value)
    return None


def usage_term_path(document: object, dotted: str) -> object:
    """`json_path` plus one selector: `details[modality=IMAGE]` is the first list item whose
    `modality` equals `IMAGE`. A provider that reports usage per modality (Gemini's
    `candidatesTokensDetails`) lists the entries in no guaranteed order, so an index would bill
    the wrong meter."""
    current = document
    for part in dotted.split("."):
        name, _, selector = part.partition("[")
        if name:
            current = _path(current, name)
        if selector:
            key, _, expected = selector.rstrip("]").partition("=")
            current = next((item for item in current if isinstance(item, dict)
                            and str(item.get(key)) == expected), None) \
                if isinstance(current, list) else None
        if current is None:
            return None
    return current


def usage_evidence(basis: dict, evidence: dict[str, Any]) -> float | None:
    """The provider-reported usage figure a `usage` basis settles on, or None when the terminal
    response does not carry a usable one.

    `terms` prices a response that reports several meters instead of one charge: the figure is
    the sum of each meter times its rate. An absent meter counts as zero (proto3 JSON omits zero
    fields), but a response carrying none of them is unobserved, never a free call."""
    amount = basis.get("amount") or {}
    terminal = evidence.get("terminal")
    terms = amount.get("terms")
    if not terms:
        raw = _path(terminal, str(amount.get("path") or ""))
        if raw is None and amount.get("missing") == 0:
            return 0.0  # the provider omits a zero meter (LeadsForge `consumedCredits`)
        return _usage_number(raw)
    total, seen = 0.0, False
    for term in terms:
        value = usage_term_path(terminal, str(term.get("path") or ""))
        if value is None:
            continue
        number = _usage_number(value)
        if number is None:
            return None
        total += number * float(term["rate"])
        seen = True
    return total if seen else None


def non_deferred_charge_micro(basis: dict, document: object) -> int:
    """A frozen charge for data present in a submission, with or without a trackable task."""
    rule = (basis.get("amount") or {}).get("non_deferred_charge") or {}
    return int(rule.get("micro") or 0) if _path(document, str(rule.get("path") or "")) else 0


