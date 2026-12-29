"""Provider plugins: pure, I/O-free functions a catalog row names as `plugin: <module>.<function>`,
one module per provider (the slug with `-` replaced by `_`). Resolved by import; no registry."""

from __future__ import annotations

import importlib
import logging
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from inspect import isfunction


def module_name(provider: str) -> str:
    return provider.replace("-", "_")


def resolve(name: str, provider: str) -> Callable:
    module, _, function = name.partition(".")
    if module != module_name(provider):
        raise ValueError(f"{name}: a row names a function of its own provider's module, "
                         f"{module_name(provider)}")
    try:
        found = getattr(importlib.import_module(f"{__name__}.{module}"), function)
    except (ImportError, AttributeError):
        raise ValueError(f"{name} does not import from {__name__}.{module}") from None
    if not isfunction(found) or function.startswith("_"):
        raise ValueError(f"{name} is not a public function")
    return found


@dataclass(frozen=True)
class Request:
    """What a plugin may read of the caller's request: the method, the query (path parameters
    included) and the parsed JSON body, or None."""

    method: str
    query: Mapping[str, object]
    body: object


@dataclass(frozen=True)
class Answer:
    """What a plugin may read of the provider's answer: the status, the headers, the raw body and
    the parsed JSON body, or None."""

    status: int
    headers: Mapping[str, str]
    raw: bytes
    body: object


def at(document: object, *steps: str | int) -> object:
    """The value under `document` at `steps` (object keys and list indexes), or None."""
    for step in steps:
        if isinstance(document, dict) and isinstance(step, str):
            document = document.get(step)
        elif isinstance(document, list) and isinstance(step, int) and step < len(document):
            document = document[step]
        else:
            return None
    return document


def blank(value: object) -> bool:
    """No text and no items: null, an empty string or an empty list."""
    return value is None or value == "" or value == []


def rows_billed(rows: object, asked: object) -> int | None:
    """How many listed `rows` a call pays for: never more than the count the request names. None
    without a list, so the hold decides; an absent or unreadable count sets no limit."""
    if not isinstance(rows, list):
        return None
    found = sum(row is not None for row in rows)
    if isinstance(asked, str) and asked.isascii() and asked.isdigit():
        asked = int(asked)
    return min(found, asked) if isinstance(asked, int) and not isinstance(asked, bool) and asked > 0 else found


def call(name: str, provider: str, *args: object) -> object:
    """A plugin's result, or None when it raises: a raising plugin is a bug, read as missing
    evidence by its hook. Only the exception's type is logged, never its message."""
    try:
        return resolve(name, provider)(*args)
    except Exception as exc:  # noqa: BLE001 - one failing plugin must never fail the call
        logging.getLogger("treg.plugins").error("plugin %s raised %s", name, type(exc).__name__)
        return None
