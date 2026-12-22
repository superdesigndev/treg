"""The provider's own charge in an answer: the member a row's settlement reads it from, and the
answer without that member. Pure: no session, no network; reads only the row it is given."""

from __future__ import annotations

import json
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

from ...jsonspans import elements, members, skip
from .schema.paths import Path, parse_path, select
from .schema.v2 import is_v2


def path_of(endpoint: dict | None) -> str | None:
    """The answer path a row settles the provider's reported charge from, in the v2 path syntax:
    its `settle.reported.path`, or for a row in today's spelling its `cost.reported_charge.path`
    under `response`, the move `scripts/catalog_v2.py` makes. None when the row reads none, or
    reads it from a header."""
    if not endpoint:
        return None
    if is_v2(endpoint):
        return ((endpoint.get("settle") or {}).get("reported") or {}).get("path")
    path = ((endpoint.get("cost") or {}).get("reported_charge") or {}).get("path")
    return f"response.{path}" if path else None


def private_path_of(endpoint: dict | None) -> str | None:
    """The answer path of what the provider charges treg (`provider_cost`), which no caller on
    treg's key is shown; None when the row declares none."""
    return ((endpoint or {}).get("provider_cost") or {}).get("path")


def provider_cost_micro(endpoint: dict | None, body: bytes) -> int | None:
    """What the answer says the provider charges treg, in micro-USD: recorded, never billed. None
    when the row declares no `provider_cost` or the answer carries no readable one."""
    path = private_path_of(endpoint)
    if not path or not body:
        return None
    try:
        found = select(path, {"response": json.loads(body)})
        value = found[0] if found else None
        if isinstance(value, bool) or not isinstance(value, (int, float, str)):
            return None
        amount = Decimal(str(value))
        return int((amount * 1_000_000).quantize(Decimal(1), rounding=ROUND_HALF_UP)) \
            if amount.is_finite() and amount >= 0 else None
    except (ValueError, RecursionError, InvalidOperation):
        return None


def shown_micro(endpoint: dict | None, observed_micro: int | None) -> int | None:
    """A recorded provider charge as the calling team may read it."""
    return None if private_path_of(endpoint) else observed_micro


def header_of(endpoint: dict | None) -> str | None:
    """The response header a v2 row settles the provider's reported charge from, lowercased;
    None when the row reads none (a path, no `settle.reported`, or today's spelling)."""
    if not endpoint or not is_v2(endpoint):
        return None
    header = ((endpoint.get("settle") or {}).get("reported") or {}).get("header")
    return header.lower() if header else None


def settle_headers(endpoint: dict | None, headers) -> dict[str, str | None] | None:
    """What of an answer's response `headers` its settlement reads, to keep beside the stored
    answer: {header: raw value}, the value None when the answer carries none; None when the row
    reads no header."""
    name = header_of(endpoint)
    if name is None:
        return None
    value = None
    for key, item in (headers.items() if hasattr(headers, "items") else headers or ()):
        key = key.decode("latin-1") if isinstance(key, bytes) else str(key)
        if key.lower() == name:
            value = item.decode("latin-1") if isinstance(item, bytes) else str(item)
            break
    return {name: value}


def without(path: str | None, body: bytes) -> bytes:
    """`body` without the member `path` names, every other byte as it was; `body` itself when
    there is nothing to remove: no path, a path that does not end in a member name, an answer that
    is not a UTF-8 JSON document, or one where the path selects nothing. A path selecting several
    objects loses the member from each, and an object naming the member twice loses both."""
    if not path or not body:
        return body
    try:
        parsed = parse_path(path)
    except ValueError:
        return body
    last = parsed.steps[-1] if parsed.steps else None
    if parsed.location != "response" or last is None or last.name is None or last.filter is not None:
        return body
    try:
        text = body.decode("utf-8")
        json.loads(text)
    except (ValueError, RecursionError):
        return body
    edits = [edit for start in _holders(text, parsed) if (edit := _drop(text, start, last.name))]
    if not edits:
        return body
    for start, end, kept in sorted(edits, reverse=True):
        text = text[:start] + kept + text[end:]
    return text.encode("utf-8")


def without_private(endpoint: dict | None, body: bytes) -> bytes:
    """`body` without the members a row's `provider_cost` names, `hide` included."""
    declared = (endpoint or {}).get("provider_cost") or {}
    for path in (declared.get("path"), *(declared.get("hide") or ())):
        body = without(path, body)
    return body


def _matching(text: str, starts: list[int], rule: tuple[str, str]) -> list[int]:
    key, value = rule
    return [at for start in starts if text[start] == "[" for at, _, item in elements(text, start)
            if isinstance(item, dict) and str(item.get(key)) == value]


def _holders(text: str, path: Path) -> list[int]:
    """Where each object holding the path's last member starts: every step but the last, walked
    as `paths.select` walks them (a repeated key reads its last occurrence)."""
    starts = [skip(text, 0)]
    if path.filter is not None:
        starts = _matching(text, starts, path.filter)
    for step in path.steps[:-1]:
        if step.every:
            starts = [at for start in starts if text[start] == "[" for at, _, _ in elements(text, start)]
        elif step.index is not None:
            starts = [items[step.index][0] for start in starts if text[start] == "["
                      and step.index < len(items := elements(text, start))]
        else:
            found = []
            for start in starts:
                if text[start] == "{":
                    named = [value_at for key, _, value_at, _ in members(text, start)[0] if key == step.name]
                    found += named[-1:]
            starts = _matching(text, found, step.filter) if step.filter is not None else found
    return [start for start in starts if text[start] == "{"]


def _drop(text: str, start: int, name: str) -> tuple[int, int, str] | None:
    """The object at `start` rewritten without every member named `name`, as (start, end, text):
    kept members, the separator that followed each and the object's own leading and trailing
    whitespace stay as they were. None when it has no such member."""
    found, end = members(text, start)
    kept = [i for i, (key, *_) in enumerate(found) if key != name]
    if len(kept) == len(found):
        return None
    if not kept:
        return start, end, "{}"
    pieces = [text[start:found[0][1]]]
    for n, i in enumerate(kept):
        pieces.append(text[found[i][1]:found[i][3]])
        if n + 1 < len(kept):
            pieces.append(text[found[i][3]:found[i + 1][1]])
    pieces.append(text[found[-1][3]:end])
    return start, end, "".join(pieces)
