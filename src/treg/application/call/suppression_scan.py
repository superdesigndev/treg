"""People opt-out: what the list does to one answer. Observe mode counts the judgement, enforce mode
acts on it; both read it here, so they cannot drift apart (docs/context/architecture/suppression.md).

Pure and picklable: enforce runs it in a separate process for a large answer."""
from __future__ import annotations

import time
from collections import defaultdict
from typing import NamedTuple

from ...domain import suppression as rules
from ...domain.suppression import answers
from ..phone_keys import keys_of_digits
from . import suppression
from .evidence import _decompress_for_scan

Against = tuple[bytes, frozenset[tuple[str, str]]]
SHARED_ROWS = 3


class Flags(NamedTuple):
    """What the endpoint is, as the row rule asks it."""

    slug_fields: frozenset[str] = frozenset()
    phone_tool: bool = False
    plain_lists: bool = False
    linkedin_tool: bool = False


def flags_of(endpoint: dict) -> Flags:
    return Flags(suppression.slug_fields(endpoint), ".phone" in str(endpoint.get("capability") or ""),
                 suppression.looks_up_companies(endpoint), rules.linkedin_tool(endpoint))


class Judgement(NamedTuple):
    """`result` is `too_large`, `unreadable`, `no_hit`, `would_cut`, `would_cut_value`, `would_withhold`
    or `would_pass`. `text` is the answer without the listed people, only for the two cuts. Counts and
    kinds only otherwise."""

    result: str
    answer_bytes: int | None = None
    reason: str = ""
    left: tuple[str, ...] = ()
    rows: int = 0
    values: int = 0
    shared_rows: tuple[int, ...] = ()
    prefilter_ms: float | None = None
    text: str | None = None


def judge(body: bytes, encoding: str, flags: Flags, against: Against, max_bytes: int) -> Judgement:
    """The answer decoded (gzip or deflate) and read against the list `against`: a fast pass looks up
    every value the row rule can ask about, and only an answer that holds a listed value goes through
    the row rule (`answers.remove`) and the count of rows per listed value (`answers.rows_holding`)."""
    raw = _decompress_for_scan(body, encoding)
    if raw is not None and len(raw) > max_bytes:
        return Judgement("too_large", answer_bytes=len(raw))
    text = rules.body_text(raw) if raw is not None else None
    if text is None:
        return Judgement("unreadable")
    started = time.perf_counter()
    values = listed_values(text, flags, against)
    prefilter_ms = round((time.perf_counter() - started) * 1000, 2)
    if not values:
        return Judgement("no_hit", prefilter_ms=prefilter_ms)
    listed = frozenset().union(*values)
    removal = answers.remove(text, flags.slug_fields, lambda *one: one in listed, keys_of_digits,
                             phone_tool=flags.phone_tool, plain_lists=flags.plain_lists,
                             linkedin_tool=flags.linkedin_tool)
    rows = answers.rows_holding(text, flags.slug_fields, values,
                                phone_tool=flags.phone_tool, linkedin_tool=flags.linkedin_tool)
    shared = tuple(n for n in rows if n > SHARED_ROWS)
    if removal.values:
        return Judgement("would_cut_value", values=removal.values, shared_rows=shared,
                         prefilter_ms=prefilter_ms, text=removal.text)
    if removal.text is None:
        return Judgement("would_withhold", reason=removal.reason, left=tuple(removal.left),
                         shared_rows=shared, prefilter_ms=prefilter_ms)
    if removal.rows:
        return Judgement("would_cut", rows=removal.rows, shared_rows=shared, prefilter_ms=prefilter_ms,
                         text=removal.text)
    return Judgement("would_pass", shared_rows=shared, prefilter_ms=prefilter_ms)


def listed_values(text: str, flags: Flags, against: Against) -> list[frozenset[tuple[str, str]]]:
    """The listed values the answer holds: for each, every reading of it in the answer. Reads what the
    row rule can ask about (`answers.identifiers`); a phone is looked up under each of its keys."""
    k, digests = against
    found: dict[tuple[str, str], set[tuple[str, str]]] = defaultdict(set)
    for kind, norm in answers.identifiers(text, flags.slug_fields, phone_tool=flags.phone_tool,
                                          linkedin_tool=flags.linkedin_tool):
        for one in sorted({norm} | keys_of_digits(norm)) if kind == "phone" else (norm,):
            if suppression.is_listed(k, digests, kind, one):
                found[kind, one].add((kind, norm))
                break
    return [frozenset(readings) for readings in found.values()]
