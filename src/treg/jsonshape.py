"""Bounded JSON inspection and projection for tool answers."""

from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass, field
from typing import Any

from . import jsontext

MAX_FIELDS = 20
MAX_FIELD_LEN = 120
MAX_ITEMS_LIMIT = 500
MAX_JSON_DEPTH = 64
_MAX_OUTLINE_PATHS = 4096
_MAX_OUTLINE_NODES = 100_000
_MAX_TRUNCATED_ARRAYS = 20
_FIELD_SEGMENT = re.compile(r"[A-Za-z0-9_-]+")
_FIELD_DECODER = json.JSONDecoder()
_NUMBER_PREFIX_RE = re.compile(r"-?(?:0|[1-9][0-9]*)(?:\.[0-9]*)?(?:[eE][+-]?[0-9]*)?")
_FIELD_PATH_ERROR = 'fields must use dot-separated keys, [] for arrays, or ["quoted keys"]'
_JSON_STRUCTURAL = re.compile(r'\\.|["{}\[\]]')
_MISSING = object()
_Path = tuple[str | None, ...]


class JSONDepthError(ValueError):
    pass


class JSONComplexityError(ValueError):
    pass


class JSONNumberError(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class _RawNumber:
    text: str


def _invalid_number(value: str) -> Any:
    raise JSONNumberError("JSON number is not finite")


def _finite_float(value: str) -> _RawNumber:
    if not math.isfinite(float(value)):
        _invalid_number(value)
    return _RawNumber(value)


def _parse_int(value: str) -> int | _RawNumber:
    if value == "-0":
        return _RawNumber(value)
    try:
        return int(value)
    except ValueError:
        return _RawNumber(value)


def _skip_ws(text: str, pos: int) -> int:
    while pos < len(text) and text[pos] in " \t\r\n":
        pos += 1
    return pos


def _valid_container_prefix(text: str, pos: int, depth: int) -> bool:
    opening = text[pos]
    pos = _skip_ws(text, pos + 1)
    if pos == len(text):
        return True
    if opening == "{":
        if text[pos] == "}":
            return depth > 0 or _skip_ws(text, pos + 1) == len(text)
        if text[pos] != '"':
            return False
        try:
            _, end = _FIELD_DECODER.raw_decode(text, pos)
        except json.JSONDecodeError as exc:
            return "Unterminated string" in exc.msg
        end = _skip_ws(text, end)
        return end == len(text) or text[end] == ":"
    if text[pos] == "]":
        return depth > 0 or _skip_ws(text, pos + 1) == len(text)
    ch = text[pos]
    if ch in ("{", "["):
        return depth >= 4 or _valid_container_prefix(text, pos, depth + 1)
    if ch == '"':
        try:
            _, end = _FIELD_DECODER.raw_decode(text, pos)
        except json.JSONDecodeError as exc:
            return "Unterminated string" in exc.msg
    elif ch == "-" or ch.isdigit():
        if ch == "-" and pos + 1 == len(text):
            return True
        if _NUMBER_PREFIX_RE.fullmatch(text, pos):
            return True
        try:
            _, end = _FIELD_DECODER.raw_decode(text, pos)
        except json.JSONDecodeError:
            return False
    elif ch in ("t", "f", "n"):
        lit = {"t": "true", "f": "false", "n": "null"}[ch]
        tail = text[pos:pos + len(lit)]
        if lit.startswith(tail) and pos + len(tail) == len(text):
            return True
        if tail != lit:
            return False
        end = pos + len(lit)
    else:
        return False
    end = _skip_ws(text, end)
    if end == len(text):
        return True
    if text[end] == ",":
        return True
    if text[end] == "]":
        return depth > 0 or _skip_ws(text, end + 1) == len(text)
    return False


def looks_like_json_prefix(text: str) -> bool:
    """Cheap prefix check so clearly non-JSON text (TOML, logs, markdown) skips outline fetches."""
    pos = _skip_ws(text, 0)
    if pos == len(text) or text[pos] not in ("{", "["):
        return False
    return _valid_container_prefix(text, pos, 0)


def parse_json(text: str) -> Any:
    """Read JSON with at most MAX_JSON_DEPTH nested containers, or raise ValueError."""
    depth = 0
    quoted = False
    for match in _JSON_STRUCTURAL.finditer(text):
        token = match[0]
        if token == '"':
            quoted = not quoted
        elif not quoted:
            if token in ("{", "["):
                depth += 1
                if depth > MAX_JSON_DEPTH:
                    raise JSONDepthError("JSON nesting is too deep")
            elif token in ("}", "]"):
                depth -= 1
                if depth < 0:
                    raise json.JSONDecodeError("Unbalanced JSON containers", text, match.start())
    try:
        return json.loads(text, parse_constant=_invalid_number, parse_float=_finite_float, parse_int=_parse_int)
    except RecursionError as exc:
        raise JSONDepthError("JSON nesting is too deep") from exc


def dump_json(value: Any) -> str:
    """Write compact JSON, preserving numeric tokens and safely escaping lone surrogates."""
    quote = json.encoder.encode_basestring

    def encode(current: Any) -> str:
        if isinstance(current, _RawNumber):
            return current.text
        if isinstance(current, str):
            return quote(current)
        if isinstance(current, dict):
            return "{" + ",".join(f"{quote(key)}:{encode(item)}" for key, item in current.items()) + "}"
        if isinstance(current, list):
            return "[" + ",".join(encode(item) for item in current) + "]"
        return json.dumps(current)

    text = encode(value)
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        quote = json.encoder.encode_basestring_ascii
        return encode(value)
    return text


def _field_path(path: str) -> _Path:
    parts: list[str | None] = []
    pos = 0
    while pos < len(path):
        if path.startswith("[]", pos):
            parts.append(None)
            pos += 2
        elif path.startswith('["', pos):
            try:
                key, end = _FIELD_DECODER.raw_decode(path, pos + 1)
            except json.JSONDecodeError as exc:
                raise ValueError(_FIELD_PATH_ERROR) from exc
            if path[end:end + 1] != "]":
                break
            parts.append(key)
            pos = end + 1
        elif match := _FIELD_SEGMENT.match(path, pos):
            parts.append(match[0])
            pos = match.end()
        else:
            break

        if pos == len(path):
            return tuple(parts)
        if path[pos] == "." and _FIELD_SEGMENT.match(path, pos + 1):
            pos += 1
        elif path[pos] != "[":
            break
    raise ValueError(_FIELD_PATH_ERROR)


def validate_projection(fields: list[str] | None, max_items: int | None) -> None:
    if fields is not None:
        if not isinstance(fields, list) or len(fields) > MAX_FIELDS:
            raise ValueError(f"fields must be a list of up to {MAX_FIELDS} paths")
        for path in fields:
            if not isinstance(path, str) or not 1 <= len(path) <= MAX_FIELD_LEN:
                raise ValueError(f"each field path must be a string of 1 to {MAX_FIELD_LEN} characters")
            _field_path(path)
    if max_items is not None and (type(max_items) is not int or not 1 <= max_items <= MAX_ITEMS_LIMIT):
        raise ValueError(f"max_items must be an integer from 1 to {MAX_ITEMS_LIMIT}")


def _display_path(path: _Path) -> str:
    parts = []
    for index, key in enumerate(path):
        if key is None:
            parts.append("[]")
        elif _FIELD_SEGMENT.fullmatch(key):
            parts.append(f".{key}" if index else key)
        else:
            parts.append(f"[{jsontext.dumps(key)}]")
    return "".join(parts) or "$"


@dataclass
class _Selection:
    fields: list[str] = field(default_factory=list)
    children: dict[str | None, _Selection] = field(default_factory=dict)


def project_json(
    value: Any, *, fields: list[str] | None = None, max_items: int | None = None, keep_positions: bool = False,
    max_nodes: int | None = None,
) -> tuple[Any, list[str], list[dict[str, Any]]]:
    """Select paths and cap arrays in source order. Missing paths are measured in the retained prefix."""
    validate_projection(fields, max_items)
    if not fields and max_items is None:
        return value, [], []
    selection = _Selection()
    for name in fields or []:
        path = _field_path(name)
        if isinstance(value, list) and path[0] is not None:
            path = (None, *path)
        node = selection
        for part in path:
            if part not in node.children:
                node.children[part] = _Selection()
            node = node.children[part]
        node.fields.append(name)

    matched: set[str] = set()
    truncated: dict[str, dict[str, Any]] = {}
    visited = 0

    def project(current: Any, node: _Selection | None, depth: int, path: _Path, keep: bool) -> Any:
        nonlocal visited
        if max_nodes is not None:
            visited += 1
            if visited > max_nodes:
                raise JSONComplexityError("JSON exceeds projection complexity limit")
        if depth > MAX_JSON_DEPTH:
            raise JSONDepthError("JSON nesting is too deep")
        if node and node.fields:
            matched.update(node.fields)
            keep = True
        if isinstance(current, dict):
            children = node.children if node else {}
            keys = current if keep else (key for key in current if key in children)
            result = {}
            for key in keys:
                child_path = (*path, key) if max_items is not None else ()
                item = project(current[key], children.get(key), depth + 1, child_path, keep)
                if item is not _MISSING:
                    result[key] = item
            return result if result or keep else _MISSING
        if isinstance(current, list):
            items = node.children.get(None) if node else None
            if items and items.fields:
                matched.update(items.fields)
                keep = True
            if not keep and items is None:
                return _MISSING
            prefix = current if max_items is None else current[:max_items]
            trim = None
            if len(prefix) < len(current):
                display = _display_path(path)
                trim = truncated.get(display)
                if trim is None and len(truncated) < _MAX_TRUNCATED_ARRAYS:
                    label = display if len(display) <= MAX_FIELD_LEN else display[:MAX_FIELD_LEN - 1] + "…"
                    trim = truncated[display] = {"path": label, "shown": 0, "total": 0}
                if trim is not None:
                    trim["total"] += len(current)
            result = []
            any_item = False
            child_path = (*path, None) if max_items is not None else ()
            for entry in prefix:
                item = project(entry, items, depth + 1, child_path, keep)
                if item is not _MISSING:
                    any_item = True
                    result.append(item)
                elif keep_positions:
                    result.append({} if isinstance(entry, dict) else [] if isinstance(entry, list) else None)
            if trim is not None:
                trim["shown"] += len(result) if any_item or keep else 0
            return result if any_item or keep else _MISSING
        return current if keep else _MISSING

    projected = project(value, selection, 0, (), not fields)
    if projected is _MISSING:
        projected = {} if isinstance(value, dict) else [] if isinstance(value, list) else None
    return projected, [name for name in dict.fromkeys(fields or []) if name not in matched], list(truncated.values())


def _string_bytes(value: str) -> int:
    return len(json.encoder.encode_basestring(value).encode("utf-8", "backslashreplace"))


def build_outline(value: Any, *, max_depth: int = 4, max_entries: int = 40,
                  max_outline_bytes: int = 3072) -> dict[str, Any]:
    """Summarize the largest paths by estimated compact JSON bytes, including UTF-8."""
    if not isinstance(value, (dict, list)):
        raise ValueError("an outline requires a JSON object or array")
    entries: dict[tuple[_Path, str], dict[str, Any]] = {}
    visited = 0

    def count(current: Any, path: _Path, depth: int) -> int:
        nonlocal visited
        visited += 1
        if visited > _MAX_OUTLINE_NODES:
            raise ValueError("JSON exceeds outline complexity limit")
        if depth > MAX_JSON_DEPTH:
            raise JSONDepthError("JSON nesting is too deep")
        track_children = depth < max_depth
        if isinstance(current, dict):
            kind = "object"
            size = 2 + max(0, len(current) - 1)
            for key, child in current.items():
                child_path = (*path, key) if track_children else ()
                size += _string_bytes(key) + 1 + count(child, child_path, depth + 1)
        elif isinstance(current, list):
            kind = "array"
            child_path = (*path, None) if track_children else ()
            size = 2 + max(0, len(current) - 1)
            for child in current:
                size += count(child, child_path, depth + 1)
        elif isinstance(current, str):
            kind, size = "string", _string_bytes(current)
        elif isinstance(current, bool):
            kind, size = "boolean", 4 if current else 5
        elif current is None:
            kind, size = "null", 4
        elif isinstance(current, _RawNumber):
            kind, size = "number", len(current.text)
        else:
            kind, size = "number", len(str(current))
        if path and depth <= max_depth:
            key = (path, kind)
            entry = entries.get(key)
            if entry is None:
                if len(entries) >= _MAX_OUTLINE_PATHS:
                    raise ValueError("JSON exceeds outline complexity limit")
                entry = entries[key] = {"type": kind, "bytes": 0}
            entry["bytes"] += size
            if kind == "array":
                entry["len"] = entry.get("len", 0) + len(current)
        return size

    total = count(value, (), 0)
    outline = {
        "root_type": "array" if isinstance(value, list) else "object",
        "total_bytes": total,
        "root_len" if isinstance(value, list) else "root_keys": len(value),
        "entries": [],
    }
    size = len(jsontext.dumps_bytes(outline, separators=(",", ":")))
    if size > max_outline_bytes:
        raise ValueError("outline byte limit is smaller than the root summary")
    for (path, _), data in sorted(entries.items(), key=lambda item: item[1]["bytes"], reverse=True):
        if len(outline["entries"]) >= max_entries:
            break
        display = _display_path(path)
        if len(display) > MAX_FIELD_LEN:
            continue
        entry = {"path": display, **data}
        entry_size = len(jsontext.dumps_bytes(entry, separators=(",", ":"))) + bool(outline["entries"])
        if size + entry_size <= max_outline_bytes:
            outline["entries"].append(entry)
            size += entry_size
    return outline
