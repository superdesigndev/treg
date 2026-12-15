"""JSON as the opt-out rules read it: every value kept, a repeated key's too."""
from __future__ import annotations

import json
import re
from collections.abc import Callable

JSON_DEPTH = 3  # how many levels of JSON inside a JSON string are read
APART = "\n\x00\n"  # ends every identifier pattern
_ESCAPE = re.compile(r'\\(?:u([0-9a-fA-F]{4})|(["\\/bfnrt]))')
_SIMPLE_ESCAPES = {'"': '"', "\\": "\\", "/": "/", "b": "\b", "f": "\f", "n": "\n", "r": "\r", "t": "\t"}


def unescape(text: str) -> str:
    """Text with its JSON escapes undone (`\\u002e` -> `.`, `\\/` -> `/`), so an identifier written
    escaped in text that is not valid JSON is still seen. One linear pass."""
    if "\\" not in text:
        return text
    return _ESCAPE.sub(lambda m: chr(int(m.group(1), 16)) if m.group(1) else _SIMPLE_ESCAPES[m.group(2)], text)


class JsonObject(list):
    """A JSON object as its (key, value) pairs, so a repeated key keeps every value."""


def loads(text: str) -> object:
    return json.loads(text, object_pairs_hook=JsonObject)


KEY = "\0key"  # ends the path of an object's key, read as a text


def json_leaves(root: object, prefix: tuple[str, ...] = (), *, keys: Callable[[list[str]], list[int]] | None = None):
    """(key path, text) for every string and number in a JSON value parsed by `loads`; a list item
    keeps its parent's path. A whole-number float is read as an int (`4155550100.0` is a phone).
    With `keys`, every object key at a position it gives is a text too, under its object's path and
    then `KEY`."""
    stack: list[tuple[tuple[str, ...], object]] = [(prefix, root)]
    while stack:
        path, value = stack.pop()
        if isinstance(value, JsonObject):
            if keys is not None:
                yield from (((*path, KEY), value[at][0]) for at in keys([k for k, _ in value]))
            stack.extend(((*path, str(k)), v) for k, v in value)
        elif isinstance(value, list):
            stack.extend((path, v) for v in value)
        elif isinstance(value, str):
            yield path, value
        elif isinstance(value, float) and value.is_integer():
            yield path, str(int(value))
        elif isinstance(value, (int, float)) and not isinstance(value, bool):
            yield path, str(value)
