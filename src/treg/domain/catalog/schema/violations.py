"""The shrink-only list of existing violations (`violations.yaml`). Every entry may only disappear:
an unlisted use fails validation, a listed entry nothing uses any more fails too, and CI compares the
list with the base branch so it never grows."""

from __future__ import annotations

from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any

import yaml
from pydantic import ValidationError

from .common import UNREAD_SPEC_WORDS

VIOLATIONS_FILE = Path(__file__).with_name("violations.yaml")
SECTIONS = ("endpoint_keys", "unread_input_words", "rejected", "legacy_holds")


@dataclass(frozen=True)
class Violations:
    endpoint_keys: Mapping[str, str] = field(default_factory=dict)
    unread_input_words: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    rejected: Mapping[tuple[str, str], str] = field(default_factory=dict)


def parse(doc: Mapping[str, Any]) -> Violations:
    # A base branch from before the section was dropped still writes an empty one.
    if unknown := sorted(k for k in set(doc) - set(SECTIONS) if doc[k]):
        raise ValueError(f"violations.yaml: unknown section {', '.join(unknown)}")
    return Violations(
        endpoint_keys={str(k): str(v["provider"]) for k, v in (doc.get("endpoint_keys") or {}).items()},
        unread_input_words={str(k): tuple(v) for k, v in (doc.get("unread_input_words") or {}).items()},
        rejected={(str(e["at"]), str(e["path"])): str(e["reason"]) for e in doc.get("rejected") or ()},
    )


def entries(doc: Mapping[str, Any]) -> set[tuple[str, ...]]:
    """Every entry as a comparable tuple, for the base-branch comparison."""
    v = parse(doc)
    return ({("endpoint_keys", k, p) for k, p in v.endpoint_keys.items()}
            | {("unread_input_words", at, w) for at, words in v.unread_input_words.items() for w in words}
            | {("rejected", at, path) for at, path in v.rejected})


@lru_cache(maxsize=1)
def load() -> Violations:
    return parse(yaml.safe_load(VIOLATIONS_FILE.read_text(encoding="utf-8")) or {})


def _loc(error: Mapping[str, Any]) -> str:
    return ".".join(str(p) for p in error["loc"])


def unlisted(at: str, exc: ValidationError, hits: set[tuple[str, str]] | None = None) -> list[dict]:
    """The errors of `exc` no `rejected` entry for `at` covers. Covered entries are added to `hits`."""
    listed = [path for (where, path) in load().rejected if where == at]
    left = []
    for error in exc.errors(include_url=False):
        loc = _loc(error)
        covering = next((p for p in listed if loc == p or loc.startswith(p + ".")), None)
        if covering is None:
            left.append(error)
        elif hits is not None:
            hits.add((at, covering))
    return left


def _spec_words(specs: object) -> Iterator[str]:
    if not isinstance(specs, Mapping):
        return
    for spec in specs.values():
        if isinstance(spec, Mapping):
            yield from (w for w in UNREAD_SPEC_WORDS if w in spec)
            yield from _spec_words(spec.get("properties"))
            if isinstance(spec.get("items"), Mapping):
                yield from _spec_words({"items": spec["items"]})


def input_words(input_schema: object) -> set[str]:
    if not isinstance(input_schema, Mapping):
        return set()
    words: set[str] = set()
    for location in ("queryParams", "pathParams", "headers"):
        words |= set(_spec_words(input_schema.get(location)))
    body = input_schema.get("body")
    if isinstance(body, Mapping):
        if isinstance(body.get("properties"), Mapping):
            words |= set(_spec_words(body["properties"]))
        elif body and all(isinstance(v, Mapping) for v in body.values()):
            words |= set(_spec_words(body))
        else:
            words |= set(_spec_words({"body": body}))
    return words


@dataclass(frozen=True)
class Use:
    """One row as the audit sees it: where it is, its provider, and the row after the merge."""
    at: str
    provider: str
    row: Mapping[str, Any]


def audit(uses: Iterable[Use], headers: Iterable[tuple[str, Mapping[str, Any]]],
          rejected_hits: set[tuple[str, str]], v: Violations | None = None) -> list[str]:
    v = v or load()
    errors: list[str] = []
    key_users: dict[str, set[str]] = {}
    words_at: dict[str, set[str]] = {}
    for use in uses:
        for key in use.row:
            key_users.setdefault(key, set()).add(use.provider)
        if words := input_words(use.row.get("input")):
            words_at[use.at] = words
    for name, header in headers:
        if words := set(_spec_words(header.get("queryParams"))):
            words_at[name] = words
    for key, provider in v.endpoint_keys.items():
        users = key_users.get(key, set())
        if extra := sorted(users - {provider}):
            errors.append(f"{key}: a single-provider key of {provider} is also used by "
                          f"{', '.join(extra)}; provider-named keys are never added to")
        if provider not in users:
            errors.append(f"violations.yaml: endpoint_keys.{key} is no longer used by {provider}; remove it")
    for at in sorted(words_at.keys() | v.unread_input_words.keys()):
        used, allowed = words_at.get(at, set()), set(v.unread_input_words.get(at, ()))
        if extra := sorted(used - allowed):
            errors.append(f"{at}: input uses {', '.join(extra)}, JSON Schema words nothing reads; "
                          "drop them, or say it with note, type, enum or a range key")
        if stale := sorted(allowed - used):
            errors.append(f"violations.yaml: unread_input_words.{at} no longer uses {', '.join(stale)}; remove it")
    for at, path in sorted(set(v.rejected) - rejected_hits):
        errors.append(f"violations.yaml: rejected {at} {path} parses now; remove it")
    return errors
