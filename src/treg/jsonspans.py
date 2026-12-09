"""Exact positions inside a JSON text, so a part can be removed with every other byte kept.

Every `text` is already known to be one valid JSON document, and every `start` is where an object
or an array of it begins."""

from __future__ import annotations

import json
from json.decoder import scanstring

_WS = " \t\n\r"
_DECODER = json.JSONDecoder()


def skip(text: str, at: int) -> int:
    """The first position from `at` on that is not whitespace."""
    while at < len(text) and text[at] in _WS:
        at += 1
    return at


def members(text: str, start: int) -> tuple[list[tuple[str, int, int, int]], int]:
    """(key, member start, value start, value end) for each member of the object at `start`, and
    where the object ends."""
    found, at = [], skip(text, start + 1)
    if text[at] == "}":
        return found, at + 1
    while True:
        key, after = scanstring(text, at + 1)
        value_at = skip(text, skip(text, after) + 1)
        _, value_end = _DECODER.scan_once(text, value_at)
        found.append((key, at, value_at, value_end))
        at = skip(text, value_end)
        if text[at] == "}":
            return found, at + 1
        at = skip(text, at + 1)


def elements(text: str, start: int) -> list[tuple[int, int, object]]:
    """(start, end, value) for each element of the array at `start`."""
    found, at = [], skip(text, start + 1)
    if text[at] == "]":
        return found
    while True:
        value, end = _DECODER.scan_once(text, at)
        found.append((at, end, value))
        at = skip(text, end)
        if text[at] == "]":
            return found
        at = skip(text, at + 1)


def without_elements(text: str, start: int, indexes: set[int]) -> str:
    """`text` without the elements at `indexes` of the array at `start`: kept elements, the
    separator that follows each and the array's own leading and trailing whitespace stay as they
    were. An array with no element left is `[]`."""
    spans = elements(text, start)
    kept = [i for i in range(len(spans)) if i not in indexes]
    if len(kept) == len(spans):
        return text
    if not kept:
        return text[:start] + "[]" + text[skip(text, spans[-1][1]) + 1:]
    pieces = [text[:spans[0][0]]]
    for n, i in enumerate(kept):
        pieces.append(text[spans[i][0]:spans[i][1]])
        if n + 1 < len(kept):
            pieces.append(text[spans[i][1]:spans[i + 1][0]])
    pieces.append(text[spans[-1][1]:])
    return "".join(pieces)


def without_members(text: str, start: int, indexes: set[int]) -> str:
    """`text` without the members at `indexes` of the object at `start`, kept like `without_elements`
    keeps elements. An object with no member left is `{}`."""
    found, end = members(text, start)
    spans = [(at, value_end) for _, at, _, value_end in found]
    kept = [i for i in range(len(spans)) if i not in indexes]
    if len(kept) == len(spans):
        return text
    if not kept:
        return text[:start] + "{}" + text[end:]
    pieces = [text[:spans[0][0]]]
    for n, i in enumerate(kept):
        pieces.append(text[spans[i][0]:spans[i][1]])
        if n + 1 < len(kept):
            pieces.append(text[spans[i][1]:spans[i + 1][0]])
    pieces.append(text[spans[-1][1]:])
    return "".join(pieces)
