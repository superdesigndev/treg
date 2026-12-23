"""Contracts and adapters: parsing, identity matching, fixture verification."""

from __future__ import annotations

import re

import json
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any

from pydantic import AnyHttpUrl, TypeAdapter, ValidationError

from ....free_mail import personal_email
from ... import plugins
from .. import outcome
from ..params import list_only, wire
from ..schema.v2 import is_v2
from . import paths as P
from . import row_filters
from .segments import SEGMENTERS

_HTTP_URL = TypeAdapter(AnyHttpUrl)


@dataclass(frozen=True)
class Check:
    """The opt-in check after a hit (`X-Treg-Route-Verify`): one more call, to `endpoint`, with the
    hit's `field` as its identity key of the same name. `prefer` orders that call's providers only.
    `when` is an expression over `{field: value}`; a hit failing it is not checked, for `skip_reason`,
    and `skip_advice` replaces the find's advice then: the caller already asked for the check.
    The check wins over the finder's own `verified`: a completed verdict other than `valid` on a
    `verified: true` hit attaches `disagree_advice`, and the finder's answer is left as it said.
    `reject` lists the verdict words that make a hit a miss under `X-Treg-Route-Verify: strict`;
    empty = the strict form is refused. `accept` lists the only words a hit passes on when a route
    variant's rule asks for strict: any other completed verdict is a miss there too.
    `name_from` is the routed endpoint that finds the person's `full_name` when the check compares
    the hit with it and the caller sent none; empty = the check needs no name."""
    endpoint: str
    field: str
    prefer: tuple[str, ...] = ()
    when: str = ""
    skip_reason: str = ""
    skip_advice: str = ""
    disagree_advice: str = ""
    reject: tuple[str, ...] = ()
    accept: tuple[str, ...] = ()
    name_from: str = ""


@dataclass(frozen=True)
class Contract:
    capability: str
    summary: str
    identity: tuple[tuple[str, ...], ...]      # variants, each a sorted tuple of key names
    identity_specs: dict[str, dict]            # identity key → its parameter spec
    derive: dict[str, str]                     # field → expression over the identity
    filters: dict[str, Any]
    output: dict[str, dict]                    # core field → {type, required?, note?}
    miss: str
    idempotent: bool = True
    # A miss rule that also sees the question: evaluated on the caller's identity merged with the
    # child's core output, after the adapter's own miss rule. A hit it marks true is a miss
    # (`question_miss`), so the route moves on. Empty = none. Used where only the question can say
    # an answer is off target (a `site:` search whose rows are all on other sites).
    question_miss: str = ""
    # True = an answer `question_miss` rules out is kept like a weak hit and the walk asks at most
    # MAX_WEAK_FALLBACKS more providers. False = the walk goes on to the end, as for a search
    # across different engines where the next one may hold the site.
    question_miss_bound: bool = False
    split: tuple[str, ...] = ()               # identity keys whose one string may name several titles (`split_values`)
    default_max_cost_usd: float | None = None  # the per-call ceiling when the caller sends none
    # One sentence the router attaches as `_treg.advice` to a HIT whose `output.verified` is not
    # true — a found contact the provider did not confirm deliverable, which an agent should verify
    # before outreach. Empty = no advice. A search contract has no `verified` output, so advice
    # set there attaches to EVERY hit — deliberate for `people.search`, whose rows carry emails
    # nobody vouched for. A suggestion only unless the caller asks for the check (`check`, below).
    advice_unverified: str = ""
    # One sentence the router attaches as `_treg.advice` when a hit's email domain does not match
    # the domain the caller asked for (`_treg.domain_match: false`). Disclose only — the answer is
    # not altered. Empty = flag only, no advice. A LinkedIn-only child often returns a former
    # employer when the caller also sent a domain. Set = the contract also takes
    # `X-Treg-Route-Domain-Match: strict`, which looks past such a hit (route.py).
    advice_domain_mismatch: str = ""
    # False = the contract exists so the archive can judge found/empty (`results.has_result_rules`
    # needs a verified adapter, and an adapter verifies only against a contract); no
    # `treg.<capability>` row is ever generated from it, however many children verify. Used where
    # the "children" are one provider's price tiers, which are not a choice treg should make.
    routed: bool = True
    # True = one verified provider is enough for a routed row (two otherwise): callers get a stable
    # id and row shape now, and a second provider joins later without a change on their side.
    single_provider: bool = False
    # Identity keys that SCOPE the answer rather than describe it: an adapter with no place for one
    # the caller sent answers about someone else entirely (a title-only search asked for the CEO of
    # one company returns CEOs of any company), so the router drops it instead of ranking it down.
    scoping: tuple[str, ...] = ()
    # Scoping key -> other identity keys that ask the same thing in a field: a {q, title} search
    # answered through a provider's {title} variant still asks for that role. Any other variant
    # that leaves the key out answers a different question.
    carried_by: dict[str, tuple[str, ...]] = field(default_factory=dict)
    # The provider order when the caller sends no `X-Treg-Route-Prefer`. Cost per hit alone ignores
    # time and reliability: for `ai-search.perplexity.answer` it ranked the cheaper, slower and less
    # reliable cloro above dataforseo. A caller's own prefer header still replaces it.
    prefer: tuple[str, ...] = ()
    # Domain suffix -> providers asked first when the caller's `domain` ends in it and the caller
    # sends no `X-Treg-Route-Prefer` (`fr: [enrow]`). The longest matching suffix wins and goes
    # ahead of `prefer`. Cost per hit is one number for every domain, but a finder's coverage
    # differs by country.
    prefer_by_domain_suffix: dict[str, tuple[str, ...]] = field(default_factory=dict)
    # Providers asked, on treg's key, after the other treg-key candidates of the same health when
    # the caller sends no `X-Treg-Route-Prefer`: a free provider that is often refused would
    # otherwise lead on price. A team's own key is never reordered by it.
    ask_last: tuple[str, ...] = ()
    # Identity key sets on which the caller's own `limit` is a target, not a cap: when the caller
    # sent exactly one of these sets and a `limit`, the route defaults to `X-Treg-Route-Min-Results:
    # <limit>` plus `X-Treg-Route-Merge: 1`, so a short answer goes on to the next provider and the
    # rows add up. A free-text `{q}` people search is a "find as many as fit" question.
    fill_limit_when: tuple[tuple[str, ...], ...] = ()
    # Rows every request fills toward, merging providers, when the caller set no limit target and
    # sent neither Min-Results nor Merge: a search whose providers each see a different slice of the
    # same population (account bios, directory pages) answers best from their union. 0 = off.
    fill_rows: int = 0
    # The per-call verdict word (`CallRecord.verdict`): `verdict_from` names the output field it is
    # read from, `verdict_words` the only words a call may be stored with, and `verdict_map` turns a
    # value of that field into one (`true` -> `verified`). Each adapter adds its provider's own
    # words. Empty `verdict_words` = this contract records no verdict.
    verdict_from: str = ""
    verdict_words: tuple[str, ...] = ()
    verdict_map: dict[str, str] = field(default_factory=dict)
    # The verdict words that DECIDE (`valid`, `invalid`): under `X-Treg-Route-Decisive` any other
    # word (unknown, catch-all, risky) sends the call on to the next provider. Empty = refused.
    verdict_decisive: tuple[str, ...] = ()
    # The check a caller may ask for with `X-Treg-Route-Verify`; None = the header is refused.
    check: Check | None = None
    # The check `X-Treg-Route-Verify: name` runs on every hit: is it on record under the name of the person asked about.
    check_name: Check | None = None
    # The output field two providers must agree on under `X-Treg-Route-Confirm`: a hit counts only
    # once another provider returns the same value. Empty = the header is refused.
    confirm: str = ""
    # The output field `X-Treg-Route-Ad-Hashes` hashes for ad platforms (`_treg.ad_hashes`): an
    # email field. Empty = the header is refused.
    ad_hashes: str = ""
    # True where a 2xx with nothing in it is the provider failing the job, not "no result": an
    # empty scraped page, an empty results list. Measured success then counts such an answer
    # against the endpoint (`stats.Tally.fold`), so a provider that answers 200 to everything
    # cannot rank on a success rate it did not earn.
    empty_is_failure: bool = False
    # True where every identity variant names the same one subject (a person's email or phone):
    # a child that reads more of the caller's keys answers the same question, so expected cost per
    # hit ranks ahead of how many keys it uses. Left false on searches, where `{title,
    # company_domain}` and `{company_domain}` are different questions.
    one_subject: bool = False
    # The output fields a COMPLETE answer carries under `X-Treg-Route-Complete`: an answer missing
    # any is weak, and an adapter that cannot map them all is asked last. Empty = more than half of
    # the output fields, the generic rule. A profile without a headline is not a profile.
    complete: tuple[str, ...] = ()
    # Output fields the generic `X-Treg-Route-Complete` bar (more than half of the output) leaves
    # out: fields added later that few providers fill, so adding them does not move the bar and
    # send a full answer on to a paid fallback. Ignored when `complete` names the fields.
    complete_skips: tuple[str, ...] = ()
    # One row shape for a list output whose rows otherwise differ per provider (`people.search`):
    # `row_of` names the list field, `row_fields` the keys a row may carry, and every row an
    # adapter maps must fill at least one of `row_needs`. An adapter that declares `row:` returns
    # rows in this shape; one that does not keeps its provider's rows. `raw` keeps the provider's
    # body either way. Empty `row_of` = no row shape.
    row_of: str = ""
    row_fields: dict[str, dict] = field(default_factory=dict)
    row_needs: tuple[str, ...] = ()
    # `row.rank_by_role`: when the caller sent the role it wants (`asked`, an identity key), rows
    # whose current title (`now`) holds it lead, rows that held it only in the past (`past`) or hold
    # no role now (`ended` set) go last, and `flag` says which: `current` or `past`. Only rows with
    # a work history (`since`, `past` or `ended` set) are judged; a bare title may be a headline. A semantic
    # search matches the whole history, so without it a former holder of the role ranks with the
    # current ones. Empty = rows keep the provider's order.
    row_rank: dict[str, str] = field(default_factory=dict)
    # Identity key -> expression over the identity and filters, a value built for a provider that
    # accepts NO variant the caller supplied (`q` from title + keywords + location, so a free-text
    # people search can answer a `{title}` request). A provider that can take the caller's own
    # fields never sees it, so its request is unchanged.
    stand_in: dict[str, str] = field(default_factory=dict)
    # Stand-in key -> the caller's identity keys and filters its text carries (`q`: [title,
    # company_domain, country]). A provider sent the stand-in counts as sending these, so scoping
    # keeps it and the filters are not ignored. A key the expression reads but this leaves out
    # keeps its scoping guard.
    stand_in_carries: dict[str, tuple[str, ...]] = field(default_factory=dict)
    # Identity key -> what to put in it, shown to the caller beside the key (`q`: describe the
    # person in words). Without one a key reads only "identity", and an agent guesses its shape.
    identity_notes: dict[str, str] = field(default_factory=dict)
    # The segment set (`segments.SEGMENTERS`) whose categories of the request a call event records
    # in `input_meta` and a route rule may match on. Empty = none.
    segments: str = ""
    # Caller key -> the row test and field(s) `X-Treg-Route-Strict-Filters` judges a list answer's
    # rows by (`row_filters.RowFilter`): a row whose field breaks the sent value leaves `output`,
    # `raw` keeps it. One marked `always` is judged without the header. Empty = strict filters only drop the providers that cannot express a filter.
    row_filters: tuple = ()

    def fill_target(self, given) -> int | None:
        """The row count a routed answer should reach for the request body `given`: its `limit`,
        when the identity keys it sent are exactly one of `fill_limit_when`, else None."""
        if not isinstance(given, dict):
            return None
        limit = given.get("limit")
        if self.fill_limit_when and not isinstance(limit, bool) and isinstance(limit, int) and limit >= 2:
            sent = {k for k, v in given.items() if k in self.identity_specs and _sent(v)}
            if any(sent == set(keys) for keys in self.fill_limit_when):
                return limit
        return self.fill_rows or None

    def rank_rows(self, identity: dict, rows: list) -> list:
        """The rows in `row_rank` order: holders of the asked role now, then rows that say nothing
        either way, then past holders and people with no role now. Only a row that carries a work
        history (`since`, `past` or `ended` set) is judged: a `title` without one may be a headline
        ('Former Developer Evangelist'), so it stays unmarked. The provider's order stands within
        each group, and a row is never dropped: the caller paid for it."""
        cfg = self.row_rank
        titles = (identity or {}).get(cfg["asked"]) if cfg else None
        asked = [w for t in (titles if isinstance(titles, list) else [titles]) if (w := _title_words(t))]
        if not asked:
            return rows
        holds = lambda v: isinstance(v, str) and any(a <= _title_words(v) for a in asked)  # noqa: E731
        ranked = []
        for r in rows:
            if not isinstance(r, dict) or not any(r.get(cfg[k]) for k in ("since", "past", "ended")):
                ranked.append((1, r))
                continue
            ended, now = bool(r.get(cfg["ended"])), holds(r.get(cfg["now"]))
            past = now or any(holds(t) for t in r.get(cfg["past"]) or [])
            flag = "current" if now and not ended else "past" if past else None
            ranked.append((0 if flag == "current" else 2 if flag or ended else 1,
                           {**r, cfg["flag"]: flag} if flag else r))
        return [r for _, r in sorted(ranked, key=lambda t: t[0])]

    @property
    def required_output(self) -> tuple[str, ...]:
        return tuple(k for k, v in self.output.items() if (v or {}).get("required"))


@dataclass(frozen=True)
class Adapter:
    endpoint_id: str
    accepts: tuple[tuple[str, ...], ...]       # identity variants (sorted key tuples)
    in_map: dict[str, str]                     # contract field → `queryParams.x` | `body.x` | `pathParams.x`
    out_map: dict[str, str]                    # core field → expression over the provider body
    miss: str
    billed_miss: str = ""                     # a miss the provider charges for: routing moves on, the caller pays the row's price
    const: dict[str, Any] = field(default_factory=dict)   # fixed provider params (`body.type: work`)
    in_expr: dict[str, str] = field(default_factory=dict) # provider param ← expression over the request (filters)
    # identity field ← expression over the provider request ({queryParams, body, pathParams}): how
    # a request names a field `in` cannot read back, because the provider takes it reshaped
    # (`e164_digits(phone)` sends the digits without `+`). It wins over `in`; the request sent ignores it.
    in_read: dict[str, str] = field(default_factory=dict)
    body_array: bool = False                   # the provider wants `[body]` (DataForSEO's task list)
    test_identity: dict[str, Any] = field(default_factory=dict)  # what the endpoint's test_request stands for, when `in` cannot read it back
    cost_units: str = ""                      # optional upper-bound chargeable units for a routed request
    filter_max: dict[str, int] = field(default_factory=dict)  # `max:` a filter this provider caps (`limit: 8`); a request above it skips the provider
    work_email: bool = False                  # the provider refuses a personal `email` (gmail.com); one counts as not given
    single: tuple[str, ...] = ()              # identity keys the provider takes one value of; a list of several counts as not given
    closed: tuple[str, ...] = ()              # keys the provider takes from its own list only; one that maps to nothing skips the provider
    additional_capabilities: tuple[str, ...] = ()  # opt-in reuse of the same request/output mapping
    route: bool = True                        # False: hit/miss evidence only, never a router candidate
    # Caller keys the provider takes only as a hint (a place folded into a semantic query, a domain
    # list its index does not enforce): the request carries them, the rows need not match them.
    # `soft:` here, plus every key whose mapped parameter the endpoint row marks `applied: soft`.
    soft: tuple[str, ...] = ()
    # `{cursor: <upstream path>}`: where the provider takes back the `next_cursor` its answer carried.
    # Cursor only: a page number over a provider whose order changes between calls (Dropleads)
    # repeats and skips rows.
    paging: dict[str, str] = field(default_factory=dict)
    # `{page | page0 | offset | cursor: <expression over the provider request>}` (`page0`: a page
    # number counted from 0): which page of the
    # answer a request asks for. Read by call events only, so a later page is a different
    # question from the first (`input_id`), never a retry of it.
    position: dict[str, str] = field(default_factory=dict)
    verified_capabilities: tuple[str, ...] = ()
    verified: bool = False
    verify_note: str = ""
    # The provider's own verdict words -> the contract's (`ok: valid`), and optionally the
    # expression that reads the provider's word when the contract's `verdict.from` field cannot
    # (a separate catch-all flag). `_verdict` is the contract's rule, attached at load.
    verdict: str = ""
    verdicts: dict[str, str] = field(default_factory=dict)
    _verdict: tuple[str, tuple[str, ...], tuple[str, ...], dict[str, str]] | None = None
    _filter_keys: tuple[str, ...] = ()        # contract filter names, set at load (always sent)
    # `row:` the contract's row field -> expression over ONE provider row; `_row_of` is the
    # contract's list field those rows fill, set at load.
    row_map: dict[str, str] = field(default_factory=dict)
    _row_of: str = ""
    _row_needs: tuple[str, ...] = ()
    _row_urls: tuple[str, ...] = ()           # row fields of `format: url`: never cut, set at load
    _row_max: dict[str, int] = field(default_factory=dict)   # row field -> its own `maxLength`, set at load
    _stand_in: dict[str, str] = field(default_factory=dict)   # the contract's `stand_in`, set at load

    def with_stand_in(self, identity: dict[str, Any], keys=None) -> dict[str, Any]:
        """The identity plus the contract's stand-in values for keys it lacks (`keys`: only these)."""
        extra = {}
        for k, expr in self._stand_in.items():
            if identity.get(k) in (None, "") and (keys is None or k in keys):
                v = P.evaluate(expr, identity)
                if v not in (None, ""):
                    extra[k] = v
        return {**identity, **extra} if extra else identity

    def to_upstream(self, identity: dict[str, Any], variant: tuple[str, ...] | None = None) -> tuple[dict[str, str], Any]:
        """(query params, JSON body) for this provider from a canonical request (identity + filters).

        Only the MATCHED variant's identity keys are sent (filters always are): a caller may hand
        treg everything it knows — email, LinkedIn URL, name, domain — and a provider that insists on
        exactly one identifier (tomba: "supply exactly one of email / domain / linkedin") must not
        receive them all. `variant=None` sends every mapped key (the verifier's fixture path)."""
        query: dict[str, str] = {}
        body: dict[str, Any] = {}
        doc = {"queryParams": query, "body": body}
        identity_keys = set(variant) if variant is not None else None
        if identity_keys and self._stand_in:
            identity = self.with_stand_in(identity, identity_keys)
        for field_name, target in self.in_map.items():
            v = identity.get(field_name)
            if v is None:
                continue
            if identity_keys is not None and field_name not in identity_keys and field_name not in (self._filter_keys or ()):
                continue
            if target.startswith("pathParams."):
                # `/v1/email-verifier/{email}`: the call path fills placeholders from the query
                # (`_marketplace_upstream` consumes them), so a path param travels as a query value.
                query[target.split(".", 1)[1]] = wire(v)
                continue
            P.set_path(doc, target, v if target.startswith("body.") else wire(v))
        # Expressions run AFTER the plain map so they can reshape a mapped value (`list(domain)`).
        for target, expr in (self.in_expr or {}).items():
            v = P.evaluate(expr, identity)
            if v is None:
                continue
            if target.startswith("pathParams."):
                query[target.split(".", 1)[1]] = wire(v)
            else:
                P.set_path(doc, target, v if target.startswith("body.") else wire(v))
        for target, v in (self.const or {}).items():
            if target.startswith("pathParams."):
                query[target.split(".", 1)[1]] = wire(v)
            else:
                P.set_path(doc, target, v if target.startswith("body.") else wire(v))
        return query, ([body] if self.body_array else body)

    def read_back(self, doc: dict[str, Any]) -> dict[str, Any]:
        """The fields `in_read` recovers from a provider request (`{queryParams, body}`)."""
        out = {}
        for name, expr in self.in_read.items():
            try:
                value = P.evaluate(expr, doc)
            except (TypeError, ValueError, AttributeError, IndexError):
                continue  # a malformed request reads back as nothing
            if value not in (None, "", []):
                out[name] = value
        return out

    def from_upstream(self, provider_body: Any) -> dict[str, Any]:
        core = {k: P.evaluate(expr, provider_body) for k, expr in self.out_map.items()}
        if self.row_map and self._row_of and isinstance(core.get(self._row_of), list):
            core[self._row_of] = self.rows(core[self._row_of])
        return core

    def rows(self, items: list) -> list[Any]:
        """Each provider row in the contract's row shape: empty values dropped, text cut to
        ROW_TEXT_MAX, or the field's own `max`. A `url` field is kept whole: a cut link points at
        another resource. A row
        the map cannot read (none of the contract's `row_needs`: the provider
        changed its shape) stays the provider's own row rather than vanish from a paid answer, and
        so does an item that is not an object."""
        out = []
        for item in items:
            if not isinstance(item, dict):
                out.append(item)
                continue
            row = {}
            for key, expr in self.row_map.items():
                v = P.evaluate(expr, item)
                if isinstance(v, str):
                    v = (v.strip() if key in self._row_urls
                         else " ".join(v.split())[:self._row_max.get(key, ROW_TEXT_MAX)]) or None
                if v not in (None, [], {}):
                    row[key] = v
            out.append(row if any(row.get(k) for k in self._row_needs) else item)
        return out

    def is_billed_miss(self, provider_body: Any) -> bool:
        """`billed_miss` holds: an answer the caller cannot use that the provider charged for."""
        return bool(self.billed_miss) and bool(P.evaluate(self.billed_miss, provider_body))

    def is_miss(self, provider_body: Any, endpoint: dict | None = None) -> bool:
        """The adapter's `miss` or `billed_miss` expression, or, for a v2 row (whose adapter only
        maps fields), the row's own 2xx miss rule."""
        if self.is_billed_miss(provider_body):
            return True
        if self.miss:
            return bool(P.evaluate(self.miss, provider_body))
        if endpoint is None:
            from ..store import load
            endpoint = load().by_id.get(self.endpoint_id) or {}
        return outcome.miss_holds(endpoint, provider_body, answer=answer_of(provider_body))

    @property
    def records_verdict(self) -> bool:
        return self._verdict is not None

    def verdict_raw(self, provider_body: Any) -> str | None:
        """The provider's own verdict word for this answer, normalized (`Catch-All` -> `catch_all`),
        or None when the contract records no verdict or the answer does not fill the contract's
        required output (a find that found nothing has no claim to report)."""
        if self._verdict is None:
            return None
        source, _, required, _ = self._verdict
        core = self.from_upstream(provider_body)
        if any(core.get(k) in (None, "") for k in required):
            return None
        return _verdict_key(P.evaluate(self.verdict, provider_body) if self.verdict else core.get(source))

    def verdict_word(self, raw: str | None) -> str | None:
        """The contract's word for a normalized provider word; None when it maps to none."""
        if raw is None or self._verdict is None:
            return None
        _, words, _, contract_map = self._verdict
        word = self.verdicts.get(raw) or contract_map.get(raw) or raw
        return word if word in words else None


def _verdict_key(value: Any) -> str | None:
    if isinstance(value, bool):
        return "true" if value else "false"
    if not isinstance(value, str) or not value.strip():
        return None
    return re.sub(r"[\s-]+", "_", value.strip().lower())


def _variants(raw) -> tuple[tuple[str, ...], ...]:
    out = []
    for v in raw or []:
        keys = tuple(sorted(v.keys() if isinstance(v, dict) else v))
        out.append(keys)
    return tuple(out)


CONTRACT_KEYS = frozenset({
    "summary", "identity", "derive", "filters", "output", "miss", "idempotent", "default_max_cost_usd",
    "advice_unverified", "advice_domain_mismatch", "routed", "single_provider", "scoping", "carried_by", "fill_rows", "prefer", "prefer_by_domain_suffix", "ask_last", "check", "check_name", "confirm", "ad_hashes",
    "empty_is_failure", "one_subject", "complete", "complete_skips", "verdict", "question_miss", "question_miss_bound", "row", "stand_in",
    "stand_in_carries", "split", "fill_limit_when", "identity_notes", "segments", "row_filters"})
# Contract keys that no longer do anything, with what replaced them. `prefer_when` ordered
# providers by the keys a caller sent; an order for one kind of request is now a published route
# rule, reviewed by a person and observed after it goes live (docs/context/architecture/route-rules.md).
RETIRED_CONTRACT_KEYS = {"prefer_when": "publish a route rule for that order"}


def retired_contract_keys(doc: dict) -> list[str]:
    """`contract <capability>: <key> is retired; <what to do>` for each retired key in `doc`."""
    return [f"contract {cap}: {key} is retired; {why}"
            for cap, c in (doc.get("contracts") or {}).items() if isinstance(c, dict)
            for key, why in RETIRED_CONTRACT_KEYS.items() if key in c]


ADAPTER_KEYS = frozenset({
    "accepts", "in", "in_expr", "in_read", "body_array", "test_identity", "cost_units", "max",
    "additional_capabilities", "route", "const", "out", "miss", "billed_miss", "verdict", "verdicts", "row",
    "paging", "position", "soft", "work_email", "single", "closed"})
# The longest text a mapped row field keeps: a row is read by an agent, and one provider's
# multi-page bio would otherwise cost more tokens than the rest of the answer.
ROW_TEXT_MAX = 300
# Words a title can drop without naming another role ('Head of Sales' holds 'Head Sales').
_TITLE_FILLER = frozenset({"a", "an", "and", "at", "for", "in", "of", "the", "to"})


def _title_words(v: object) -> set[str]:
    """A title's words, lowercased, singular ('Evangelists' is 'evangelist') and without filler:
    a title holds an asked role when it has every word of it ('Senior Developer Evangelist' holds
    'Developer Evangelist'; 'Developer Advocate' does not). Any script's letters count, and `+`, `#`
    and an inner `.` stay in the word, so 'C++', 'C#' and 'C' are three roles; a title written
    without spaces ('高级产品经理') is one word, so it holds only itself."""
    if not isinstance(v, str):
        return set()
    words = re.findall(r"[\w+#]+(?:\.[\w+#]+)*", v.lower())
    return {w[:-1] if len(w) > 3 and w.endswith("s") and not w.endswith("ss") and w.isascii() else w
            for w in words if w not in _TITLE_FILLER}


def _known_keys(what: str, raw: object, known: frozenset[str]) -> dict:
    if not isinstance(raw, dict):
        raise ValueError(f"{what}: a mapping")
    if unknown := sorted(set(raw) - known):
        raise ValueError(f"{what}: unknown key {', '.join(unknown)}")
    return raw


# The type words contracts used before the one vocabulary. CI loads the base branch's catalog with
# a pull request's code (`scripts/catalog_dump.py`), so a base written in them must still parse.
_EARLIER = {"str": "string", "text": "string", "int": "integer", "float": "number", "bool": "boolean",
            "dict": "object", "any": "object", "list": "array", "url": "string"}


def _field_spec(raw: object) -> dict:
    """A contract field written as a type word (`string`) or as a spec mapping, as a spec."""
    spec = dict(raw) if isinstance(raw, dict) else {"type": str(raw)}
    if isinstance(spec.get("type"), str) and spec["type"] in _EARLIER:
        if spec["type"] == "url":
            spec["format"] = "url"
        spec["type"] = _EARLIER[spec["type"]]
    if "max" in spec and spec.get("type") == "string":
        spec["maxLength"] = spec.pop("max")
    return spec


def _expressions(what: str, *exprs: object) -> None:
    for expr in exprs:
        try:
            P.parse(expr)
        except ValueError as exc:
            raise ValueError(f"{what}: {exc}") from None


def parse_contracts(doc: dict) -> dict[str, Contract]:
    out = {}
    for cap, c in (doc.get("contracts") or {}).items():
        # A retired key is skipped, so a catalog written before it was retired still loads; the
        # catalog validator refuses it in the shipped catalog (`retired_contract_keys`).
        _known_keys(f"contract {cap}", c, CONTRACT_KEYS | RETIRED_CONTRACT_KEYS.keys())
        c = {**c, **{section: {k: _field_spec(v) for k, v in c[section].items()}
                     for section in ("filters", "output") if isinstance(c.get(section), dict)}}
        if isinstance(c.get("row"), dict) and isinstance(c["row"].get("fields"), dict):
            c["row"] = {**c["row"], "fields": {k: _field_spec(v) for k, v in c["row"]["fields"].items()}}
        _expressions(f"contract {cap}", *(c.get("derive") or {}).values(), *(c.get("stand_in") or {}).values(),
                     *([c["miss"]] if c.get("miss") else []),
                     *([c["question_miss"]] if c.get("question_miss") else []),
                     *(c[k]["when"] for k in ("check", "check_name") if isinstance(c.get(k), dict) and c[k].get("when")))
        types = {}
        for v in c.get("identity") or []:
            if isinstance(v, dict):
                types.update({k: _field_spec(t) for k, t in v.items()})
        if stray := sorted(set(c.get("stand_in") or {}) - set(types)):
            raise ValueError(f"contract {cap}: stand_in must name identity keys, got {stray}")
        scoping = c.get("scoping") or []
        if not isinstance(scoping, list) or any(k not in types for k in scoping):
            # A typo'd key would silently scope nothing; failing the routing load instead makes
            # every `treg.*` capability disappear, which test_routing notices at once.
            raise ValueError(f"contract {cap}: scoping must list identity keys of the contract, got {scoping!r}")
        for section in ("output", "filters"):
            for k, spec in (c.get(section) or {}).items():
                mode = spec.get("analytics", "skip") if isinstance(spec, dict) else "skip"
                if mode not in ("key", "value", "skip") or (section == "filters" and mode == "key"):
                    # Where a field lands in a call event (application/call_events.py): a typo
                    # must fail loudly, never quietly emit an identifier as a plain value.
                    raise ValueError(f"contract {cap}: {section}.{k} analytics must be key, value or skip "
                                     f"(filters: value or skip), got {mode!r}")
        for k, spec in (c.get("filters") or {}).items():
            if isinstance(spec, dict) and ("min" in spec or "max" in spec) and (
                    spec.get("type") != "integer" or type(spec.get("min")) is not int or spec["min"] < 1
                    or ("max" in spec and (type(spec["max"]) is not int or spec["max"] < spec["min"]))):
                raise ValueError(f"contract {cap}: filters.{k} range needs type integer, a whole min of at least 1 "
                                 f"and, when declared, a whole max of at least min, got {spec!r}")
        out[cap] = Contract(
            capability=cap, summary=str(c.get("summary") or ""), identity=_variants(c.get("identity")),
            identity_specs=types, derive=dict(c.get("derive") or {}),
            filters=dict(c.get("filters") or {}),
            output=dict(c.get("output") or {}),
            miss=str(c.get("miss") or ""), idempotent=bool(c.get("idempotent", True)),
            question_miss=str(c.get("question_miss") or ""),
            question_miss_bound=bool(c.get("question_miss_bound")),
            split=_parse_split(cap, c.get("split"), types),
            default_max_cost_usd=(float(c["default_max_cost_usd"]) if c.get("default_max_cost_usd") is not None else None),
            advice_unverified=str(c.get("advice_unverified") or ""),
            advice_domain_mismatch=str(c.get("advice_domain_mismatch") or ""),
            routed=bool(c.get("routed", True)), single_provider=bool(c.get("single_provider", False)),
            scoping=tuple(str(k) for k in scoping),
            carried_by=_parse_carried_by(cap, c.get("carried_by"), types, scoping),
            prefer=tuple(str(p).lower() for p in c.get("prefer") or ()),
            prefer_by_domain_suffix=_parse_prefer_by_domain_suffix(cap, c.get("prefer_by_domain_suffix"), types),
            ask_last=tuple(str(p).lower() for p in c.get("ask_last") or ()),
            fill_limit_when=_parse_fill_limit_when(cap, c.get("fill_limit_when"), types, c),
            fill_rows=_parse_fill_rows(cap, c.get("fill_rows"), c),
            check=_parse_check(cap, c.get("check"), c.get("output") or {}),
            check_name=_parse_check(cap, c.get("check_name"), c.get("output") or {}),
            confirm=_parse_confirm(cap, c.get("confirm"), c.get("output") or {}),
            ad_hashes=_parse_output_field(cap, "ad_hashes", c.get("ad_hashes"), c.get("output") or {}),
            empty_is_failure=bool(c.get("empty_is_failure", False)),
            one_subject=bool(c.get("one_subject", False)),
            complete=_parse_complete(cap, c.get("complete"), c.get("output") or {}),
            complete_skips=_parse_complete(cap, c.get("complete_skips"), c.get("output") or {}),
            stand_in={str(k): str(v) for k, v in (c.get("stand_in") or {}).items()},
            stand_in_carries=_parse_stand_in_carries(cap, c.get("stand_in_carries"), c.get("stand_in") or {},
                                                     {*types, *(c.get("filters") or {})}),
            identity_notes=_parse_identity_notes(cap, c.get("identity_notes"), types),
            segments=_parse_segments(cap, c.get("segments")),
            row_filters=row_filters.parse(cap, c.get("row_filters"), {*types, *(c.get("filters") or {})},
                                          (c.get("row") or {}).get("fields") if isinstance(c.get("row"), dict) else None),
            **_parse_row(cap, c.get("row"), c.get("output") or {}, types),
            **_parse_verdict(cap, c.get("verdict")))
    return out


def _parse_split(cap: str, raw, types: dict) -> tuple[str, ...]:
    """`split: [title]`, each an identity key that also takes a list."""
    if not isinstance(raw or [], list) or any("array" not in (types.get(k) or {}).get("type", ()) for k in raw or []):
        raise ValueError(f"contract {cap}: split lists identity keys that take an array, got {raw!r}")
    return tuple(raw or ())


def _parse_segments(cap: str, raw) -> str:
    if raw is None:
        return ""
    if raw not in SEGMENTERS:
        raise ValueError(f"contract {cap}: segments names one of {sorted(SEGMENTERS)}, got {raw!r}")
    return raw


def _parse_carried_by(cap: str, raw, types: dict, scoping: list) -> dict[str, tuple[str, ...]]:
    if raw is None:
        return {}
    if (not isinstance(raw, dict) or not raw
            or any(k not in scoping or not isinstance(v, list) or not v or any(x not in types or x == k for x in v)
                   for k, v in raw.items())):
        raise ValueError(f"contract {cap}: carried_by maps scoping keys to other identity keys, got {raw!r}")
    return {k: tuple(v) for k, v in raw.items()}


def _parse_stand_in_carries(cap: str, raw, stand_in: dict, keys: set) -> dict[str, tuple[str, ...]]:
    if raw is None:
        return {}
    if (not isinstance(raw, dict) or not raw
            or any(k not in stand_in or not isinstance(v, list) or not v
                   or any(x not in keys or x == k or not re.search(rf"\b{re.escape(str(x))}\b", stand_in[k]) for x in v)
                   for k, v in raw.items())):
        raise ValueError(f"contract {cap}: stand_in_carries maps stand_in keys to the identity keys and "
                         f"filters their expression reads, got {raw!r}")
    return {k: tuple(v) for k, v in raw.items()}


def _parse_identity_notes(cap: str, raw, types: dict) -> dict[str, str]:
    if raw is None:
        return {}
    if (not isinstance(raw, dict) or not raw
            or any(k not in types or not isinstance(v, str) or not v.strip() for k, v in raw.items())):
        raise ValueError(f"contract {cap}: identity_notes maps identity keys to a non-empty note, got {raw!r}")
    return {k: v.strip() for k, v in raw.items()}


def _parse_fill_rows(cap: str, raw, c: dict) -> int:
    if raw is None:
        return 0
    lists = [k for k, v in (c.get("output") or {}).items() if isinstance(v, dict) and v.get("type") == "array" and v.get("required")]
    if isinstance(raw, bool) or not isinstance(raw, int) or raw < 2 or not lists:
        raise ValueError(f"contract {cap}: fill_rows is a row count of 2 or more on a contract with a list output, got {raw!r}")
    return raw


def _parse_fill_limit_when(cap: str, raw, types: dict, c: dict) -> tuple[tuple[str, ...], ...]:
    if raw is None:
        return ()
    lists = [k for k, v in (c.get("output") or {}).items() if isinstance(v, dict) and v.get("type") == "array" and v.get("required")]
    if (not isinstance(raw, list) or not raw or "limit" not in (c.get("filters") or {}) or not lists
            or any(not isinstance(keys, list) or not keys or any(not isinstance(k, str) or k.strip() not in types
                                                                 for k in keys) for keys in raw)):
        # A set that can never match would quietly leave every request at one provider's answer.
        raise ValueError(f"contract {cap}: fill_limit_when lists identity key sets ([[q]]) and needs a "
                         f"`limit` filter and a list output, got {raw!r}")
    return tuple(tuple(k.strip() for k in keys) for keys in raw)


def _parse_prefer_by_domain_suffix(cap: str, raw, types: dict) -> dict[str, tuple[str, ...]]:
    if raw is None:
        return {}
    if "domain" not in types or not isinstance(raw, dict) or not raw:
        raise ValueError(f"contract {cap}: prefer_by_domain_suffix maps one or more domain suffixes to "
                         "providers and needs a `domain` identity key")
    out = {}
    for suffix, providers in raw.items():
        key = suffix.strip().lower().strip(".") if isinstance(suffix, str) else ""
        if (not key or not isinstance(providers, list) or not providers
                or any(not isinstance(p, str) or not p.strip() for p in providers)):
            # A rule that names no provider would match and reorder nothing: fail the load instead
            # of quietly routing that country by cost per hit.
            raise ValueError(f"contract {cap}: prefer_by_domain_suffix.{suffix} must list one or more provider names")
        out[key] = tuple(p.strip().lower() for p in providers)
    return out


def default_prefer(contract: Contract, identity: dict[str, Any]) -> list[str]:
    """The provider order a caller who sent no `X-Treg-Route-Prefer` gets: the providers named for
    the longest suffix of the identity's `domain`, then the contract's `prefer`. An order for one
    kind of request is a published route rule (`application/call/route_rules.py`), never a contract
    field."""
    first: tuple[str, ...] = ()
    domain = identity.get("domain")
    if contract.prefer_by_domain_suffix and isinstance(domain, str):
        host = domain.strip().lower().rstrip(".")
        matches = [s for s in contract.prefer_by_domain_suffix if host == s or host.endswith("." + s)]
        if matches:
            first = contract.prefer_by_domain_suffix[max(matches, key=len)]
    return [*first, *(p for p in contract.prefer if p not in first)]


def _parse_row(cap: str, raw, output: dict, types: dict) -> dict:
    if not raw:
        return {}
    of, fields = raw.get("of") if isinstance(raw, dict) else None, (raw or {}).get("fields") if isinstance(raw, dict) else None
    if of not in output or (output[of] or {}).get("type") != "array" or not isinstance(fields, dict) or not fields:
        raise ValueError(f"contract {cap}: row needs `of` (a list field of its output) and `fields`")
    needs = tuple(str(k) for k in raw.get("needs") or ())
    if not needs or any(k not in fields for k in needs):
        raise ValueError(f"contract {cap}: row `needs` must name one or more of its `fields`")
    row_fields = {str(k): _field_spec(v) for k, v in fields.items()}
    rank = raw.get("rank_by_role") or {}
    if rank and (not isinstance(rank, dict) or set(rank) != {"asked", "now", "since", "past", "ended", "flag"}
                 or rank["asked"] not in types
                 or any(rank[k] not in row_fields for k in ("now", "since", "past", "ended", "flag"))):
        # A misnamed field would rank nothing and flag nothing, silently.
        raise ValueError(f"contract {cap}: row rank_by_role maps asked (an identity key) and now, since, past, ended, "
                         f"flag (row fields), got {rank!r}")
    for k, spec in row_fields.items():
        if "maxLength" in spec and (isinstance(spec["maxLength"], bool) or not isinstance(spec["maxLength"], int)
                                    or spec["maxLength"] < 1 or spec.get("type") != "string"
                                    or spec.get("format") == "url"):
            # A text field may keep more than ROW_TEXT_MAX where an agent needs it to judge a row;
            # a URL is never cut.
            raise ValueError(f"contract {cap}: row field {k} `maxLength` is a positive whole number on a "
                             "string field that is not a URL")
    return {"row_of": str(of), "row_fields": row_fields, "row_needs": needs,
            "row_rank": {str(k): str(v) for k, v in rank.items()}}


def _parse_complete(cap: str, raw, output: dict) -> tuple[str, ...]:
    fields = tuple(str(k) for k in raw or ())
    if unknown := [k for k in fields if k not in output]:
        raise ValueError(f"contract {cap}: complete names fields outside its output: {', '.join(unknown)}")
    return fields


def _parse_check(cap: str, raw, output: dict) -> Check | None:
    if not raw:
        return None
    if not isinstance(raw, dict) or not raw.get("endpoint") or raw.get("field") not in output:
        raise ValueError(f"contract {cap}: check needs an `endpoint` and a `field` from its output")
    if bool(raw.get("when")) != bool(raw.get("skip_reason")):
        raise ValueError(f"contract {cap}: check `when` and `skip_reason` come together")
    if raw.get("skip_advice") and not raw.get("when"):
        raise ValueError(f"contract {cap}: check `skip_advice` needs a `when`")
    if raw.get("disagree_advice") and "verified" not in output:
        raise ValueError(f"contract {cap}: check `disagree_advice` needs a `verified` output")
    reject = raw.get("reject") or []
    if not isinstance(reject, list) or not all(isinstance(w, str) and w for w in reject):
        raise ValueError(f"contract {cap}: check `reject` is a list of verdict words")
    accept = raw.get("accept") or []
    if not isinstance(accept, list) or not all(isinstance(w, str) and w for w in accept):
        raise ValueError(f"contract {cap}: check `accept` is a list of verdict words")
    if set(accept) & set(reject):
        raise ValueError(f"contract {cap}: check `accept` and `reject` share a word")
    return Check(endpoint=str(raw["endpoint"]), field=str(raw["field"]),
                 prefer=tuple(str(p).lower() for p in raw.get("prefer") or ()),
                 when=str(raw.get("when") or ""), skip_reason=str(raw.get("skip_reason") or ""),
                 skip_advice=str(raw.get("skip_advice") or ""),
                 disagree_advice=str(raw.get("disagree_advice") or ""), reject=tuple(reject),
                 accept=tuple(accept),
                 name_from=str(raw.get("name_from") or ""))


def _parse_confirm(cap: str, raw, output: dict) -> str:
    return _parse_output_field(cap, "confirm", raw, output)


def _parse_output_field(cap: str, key: str, raw, output: dict) -> str:
    if not raw:
        return ""
    if raw not in output:
        raise ValueError(f"contract {cap}: {key} must name a field of its output, got {raw!r}")
    return str(raw)


def _parse_verdict(cap: str, raw) -> dict:
    if not raw:
        return {}
    words = tuple(str(w) for w in raw.get("words") or ())
    mapping = {_verdict_key(k) or str(k): str(v) for k, v in (raw.get("map") or {}).items()}
    if not raw.get("from") or not words or any(v not in words for v in mapping.values()):
        raise ValueError(f"contract {cap}: verdict needs `from`, `words`, and a `map` into those words")
    decisive = tuple(str(w) for w in raw.get("decisive") or ())
    if any(w not in words for w in decisive):
        raise ValueError(f"contract {cap}: verdict `decisive` must be among its `words`")
    return {"verdict_from": str(raw["from"]), "verdict_words": words, "verdict_map": mapping,
            "verdict_decisive": decisive}


def _paging(eid: str, raw, out: dict) -> dict[str, str]:
    """`paging: {cursor: <body. or queryParams. path>}`, beside the `out.next_cursor` it pages with."""
    if not raw:
        return {}
    if (not isinstance(raw, dict) or list(raw) != ["cursor"]
            or not str(raw["cursor"]).startswith(("body.", "queryParams."))):
        raise ValueError(f"adapter {eid}: paging is {{cursor: <body. or queryParams. path>}}")
    if "next_cursor" not in out:
        raise ValueError(f"adapter {eid}: paging.cursor needs out.next_cursor")
    return {str(k): str(v) for k, v in raw.items()}


POSITION_KINDS = ("page", "page0", "offset", "cursor")


def _position(eid: str, raw) -> dict[str, str]:
    """`position: {page: queryParams.page}`: one kind, read from one expression."""
    if not raw:
        return {}
    if not isinstance(raw, dict) or len(raw) != 1 or next(iter(raw)) not in POSITION_KINDS:
        raise ValueError(f"adapter {eid}: position is {{page | page0 | offset | cursor: <expression>}}")
    return {str(k): str(v) for k, v in raw.items()}


def _soft(eid: str, raw) -> tuple[str, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list) or not all(isinstance(k, str) and k for k in raw):
        raise ValueError(f"adapter {eid}: soft is a list of key names")
    return tuple(raw)


def _work_email(eid: str, a: dict) -> bool:
    if "work_email" not in a:
        return False
    if a["work_email"] is not True or not any("email" in v for v in _variants(a.get("accepts"))):
        raise ValueError(f"adapter {eid}: work_email is true, on an adapter that accepts email")
    return True


def _single(eid: str, a: dict) -> tuple[str, ...]:
    """`single: [title]`, each a key the adapter accepts."""
    raw = a.get("single") or []
    if not isinstance(raw, list) or any(not any(k in v for v in _variants(a.get("accepts"))) for k in raw):
        raise ValueError(f"adapter {eid}: single lists keys the adapter accepts, got {raw!r}")
    return tuple(raw)


def _closed(eid: str, a: dict) -> tuple[str, ...]:
    """`closed: [industry]`, each a key an `in_expr` translates into the provider's own list."""
    raw = a.get("closed") or []
    read = {n for e in (a.get("in_expr") or {}).values() for n in re.findall(r"[A-Za-z_]\w*", e)}
    if not isinstance(raw, list) or any(k not in read or k in (a.get("in") or {}) for k in raw):
        raise ValueError(f"adapter {eid}: closed lists keys in_expr translates, got {raw!r}")
    return tuple(raw)


def parse_adapters(doc: dict) -> dict[str, Adapter]:
    out = {}
    for eid, a in (doc.get("adapters") or {}).items():
        _known_keys(f"adapter {eid}", a, ADAPTER_KEYS)
        _expressions(f"adapter {eid}", *(a.get("in_expr") or {}).values(), *(a.get("in_read") or {}).values(),
                     *(a.get("out") or {}).values(), *_position(eid, a.get("position")).values(),
                     *(a.get("row") or {}).values(), *(a[k] for k in ("miss", "billed_miss", "verdict") if a.get(k)))
        out[eid] = Adapter(
            endpoint_id=eid, accepts=_variants(a.get("accepts")), in_map=dict(a.get("in") or {}),
            in_expr=dict(a.get("in_expr") or {}), in_read=dict(a.get("in_read") or {}),
            body_array=bool(a.get("body_array")),
            test_identity=dict(a.get("test_identity") or {}),
            cost_units=str(a.get("cost_units") or ""),
            filter_max={str(k): int(v) for k, v in (a.get("max") or {}).items()},
            work_email=_work_email(eid, a),
            single=_single(eid, a),
            closed=_closed(eid, a),
            additional_capabilities=tuple(a.get("additional_capabilities") or ()),
            route=a.get("route", True) is not False,
            soft=_soft(eid, a.get("soft")),
            paging=_paging(eid, a.get("paging"), a.get("out") or {}),
            position=_position(eid, a.get("position")),
            const=dict(a.get("const") or {}), out_map=dict(a.get("out") or {}), miss=str(a.get("miss") or ""),
            billed_miss=str(a.get("billed_miss") or ""),
            row_map={str(k): str(v) for k, v in (a.get("row") or {}).items()},
            verdict=str(a.get("verdict") or ""),
            verdicts={_verdict_key(k) or str(k): str(v) for k, v in (a.get("verdicts") or {}).items()})
    return out


def miss_status(endpoint: dict) -> int | None:
    """The ERROR status this endpoint's YAML declares as "no result" (`miss: {status, means}`),
    or None. Only a 4xx counts: a `status: 200` block documents a 2xx the adapter's own `miss`
    predicate decides, and honouring it here would call every success a miss. A v2 row lists its
    statuses; this is the first."""
    m = endpoint.get("miss")
    if is_v2(endpoint):
        return m["status"][0] if isinstance(m, dict) and m.get("status") else None
    if isinstance(m, dict) and m.get("status") is not None:
        try:
            status = int(m["status"])
        except (TypeError, ValueError):
            return None
        return status if 400 <= status < 500 else None
    return None


def declared_miss(endpoint: dict, status: int, body: Any) -> bool:
    """True when a child's ERROR status is the endpoint's declared "no result" answer — the ONE
    reader of the `miss:` block for the router and the arena, so both agree.

    `miss: {status}` matches on status alone. `miss: {status, when}` adds a body predicate in the
    adapter expression language (`when: "error_code == 'NO_MATCH'"`) for providers whose one
    status carries both a miss and a fault (prospeo 400: NO_MATCH vs INVALID_DATAPOINTS). `body`
    is the raw bytes or the parsed document; only a JSON object can satisfy a predicate, and a
    predicate that raises reads as "not a miss"."""
    if is_v2(endpoint):
        doc = _document(body)
        raw = bytes(body) if isinstance(body, (bytes, bytearray)) else body.encode() \
            if isinstance(body, str) else json.dumps(body).encode()
        return outcome.status_miss(endpoint, status, doc,
                                   answer=plugins.Answer(status=status, headers={}, raw=raw, body=doc))
    if status != miss_status(endpoint):
        return False
    return _body_matches((endpoint.get("miss") or {}).get("when"), body)


def declared_not_found(endpoint: dict, status: int, body: Any) -> bool:
    """True when a child's answer is the endpoint's declared "the target does not exist" answer
    (`not_found: {status, when?, means}`): the page or record is gone at its source, so another
    provider can only find the same nothing, or answer an empty page that looks like a success.
    `status` is one status or a list (a 2xx is allowed: some providers answer 200 and name the
    target's 404 in the body); `when` narrows it with a body predicate, as for `miss:`."""
    if is_v2(endpoint):
        return outcome.not_found(endpoint, status, _document(body))
    nf = endpoint.get("not_found")
    if not isinstance(nf, dict) or nf.get("status") is None:
        return False
    wanted = nf["status"] if isinstance(nf["status"], list) else [nf["status"]]
    try:
        if status not in {int(s) for s in wanted}:
            return False
    except (TypeError, ValueError):
        return False
    return _body_matches(nf.get("when"), body)


def _document(body: Any) -> Any:
    if isinstance(body, (bytes, bytearray, str)):
        try:
            return json.loads(body)
        except ValueError:
            return None
    return body


def _body_matches(when: Any, body: Any) -> bool:
    """No predicate matches every body; a predicate matches only a JSON object it evaluates true on."""
    if not when:
        return True
    doc = body
    if isinstance(body, (bytes, bytearray, str)):
        try:
            doc = json.loads(body)
        except ValueError:
            return False
    if not isinstance(doc, dict):
        return False
    try:
        return bool(P.evaluate(str(when), doc))
    except Exception:  # noqa: BLE001 — a broken predicate must never crash a call
        return False


def _as_url(v: Any) -> str | None:
    """An http(s) URL with a dotted host and no userinfo, or None. Parsing is the WHATWG parser's;
    the value is kept as sent, a scheme-less one with `https://` added."""
    if not isinstance(v, str) or not (s := v.strip()):
        return None
    candidate = s if re.match(r"(?i)https?://", s) else "https://" + s
    try:
        url = _HTTP_URL.validate_python(candidate)
    except ValidationError:
        return None
    host = (url.host or "").strip(".")
    if url.username is not None or not ("." in host or host.startswith("[")):
        return None
    return candidate


def _is_day(v: Any) -> bool:
    """A real calendar day written YYYY-MM-DD."""
    if not isinstance(v, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", v):
        return False
    try:
        date.fromisoformat(v)
    except ValueError:
        return False
    return True


def _normaliser(spec: dict):
    """How an identity value of this spec is normalised before matching: a `format: url` value is
    read as a URL; any other value is used as sent."""
    return _as_url if (spec or {}).get("format") == "url" else None


def _sent(v: Any) -> bool:
    """A null, a blank string, or a list holding nothing else is not sent: `{country: []}` names no
    country, and treating it as one would match an identity that asks for nothing."""
    if isinstance(v, list):
        return any(_sent(x) for x in v)
    return v is not None and not (isinstance(v, str) and not v.strip())


def invalid_identity(contract: Contract, given: dict[str, Any]) -> list[dict[str, Any]]:
    """The caller's identity fields, and boolean and date filters, that are present but unreadable: a
    `format: url` field that reads as no URL (`N/A`, a bare word), a stand-in key (text the
    contract can write itself) that is not a string, a boolean filter that is not true or false
    (`"false"` or `0` would otherwise read as asked for), a `format: date` filter that is not a
    YYYY-MM-DD day. Every other declared rule is the
    parameter check's (`catalog.params`)."""
    bad = []
    flags = [(k, "bool") for k, spec in (contract.filters or {}).items() if (spec or {}).get("type") == "boolean"]
    days = [(k, "YYYY-MM-DD date") for k, spec in (contract.filters or {}).items() if (spec or {}).get("format") == "date"]
    # A closed (or strict) filter's value outside its declared values asks nothing the providers can
    # answer: without this the parameter check's `log` mode let `platform: twitter` pass unread.
    picks = [(k, "one of " + ", ".join(map(str, spec["enum"]))) for k, spec in (contract.filters or {}).items()
             if ((spec or {}).get("strict") or (spec or {}).get("closed")) and isinstance((spec or {}).get("enum"), list)]
    for k, kind in [*((k, None) for k in contract.identity_specs), *flags, *days, *picks]:
        v = given.get(k)
        spec = contract.identity_specs.get(k) or {}
        if (k, kind) in picks:
            # Exact, as the parameter check reads an enum: `X` is refused here as it is there
            wrong = _sent(v) and v not in contract.filters[k]["enum"]
        elif kind == "bool":
            wrong = v is not None and not isinstance(v, bool)
        elif (k, kind) in days:
            wrong = v not in (None, "") and not _is_day(v)
        elif not _sent(v):
            wrong = False
        elif (norm := _normaliser(spec)) is not None:
            kind, wrong = spec["format"], norm(v) is None
        else:
            kind, wrong = "text", k in contract.stand_in and not isinstance(v, str)
        if wrong:
            shown = v if isinstance(v, str) else json.dumps(v, default=str)
            bad.append({"field": k, "type": kind,
                        "value": shown[:200].encode("utf-8", "backslashreplace").decode("utf-8")})
    return bad


def flags_off(contract: Contract, identity: dict[str, Any]) -> dict[str, Any]:
    """The identity without the bool filters that are off and the date filters not sent. An unsent or `false` flag asks for
    nothing, so it is no part of the question: a provider sample keyed on it would move every
    request that never sent the flag."""
    off = {k for k, spec in (contract.filters or {}).items()
           if ((spec or {}).get("type") == "boolean" and identity.get(k) is not True)
           or ((spec or {}).get("format") == "date" and identity.get(k) in (None, ""))}
    return {k: v for k, v in identity.items() if k not in off} if off else identity


def canonical_identity(contract: Contract, given: dict[str, Any]) -> tuple[dict[str, Any], tuple[str, ...] | None]:
    """The caller's fields + everything derivable → (identity, the variant they supplied), or
    (identity, None) when no variant is complete. Derived keys count for matching adapters."""
    ident = {k: v for k, v in given.items() if k in contract.identity_specs and _sent(v)}
    supplied = next((v for v in contract.identity if all(k in ident for k in v)), None)
    if supplied is None:
        return ident, None
    for k, spec in contract.identity_specs.items():
        if k in ident and (norm := _normaliser(spec)):
            ident[k] = norm(ident[k]) or ident[k]
    for _ in range(2):  # derive until stable (join needs first+last; split needs full_name)
        for k, expr in contract.derive.items():
            if ident.get(k) in (None, ""):
                v = P.evaluate(expr, ident)
                if v not in (None, ""):
                    ident[k] = v
    for k, spec in (contract.filters or {}).items():  # shared filters ride with the identity
        v = given.get(k)
        if (spec or {}).get("type") == "integer" and isinstance(v, str) and 0 < len(v.strip()) <= 18 \
                and v.strip().isascii() and v.strip().isdigit():
            v = int(v.strip())  # the parameter check accepts ASCII digits for an integer; transforms read numbers
        ident[k] = v if _sent(v) else (spec or {}).get("default")
    return ident, supplied


def split_values(contract: Contract, identity: dict[str, Any]) -> dict[str, Any]:
    """The identity as providers are asked it: a `split` key's joined string as a list. Not part of
    `canonical_identity`: route rules and call events match the value the caller wrote."""
    return {k: P.titles(v) if k in contract.split else v for k, v in identity.items()}


def adapter_accepts(adapter: Adapter, identity: dict[str, Any]) -> tuple[str, ...] | None:
    """The first accepted variant fully present in the (derived) identity, or None. Only when the
    caller's own fields fit none does a contract stand-in (`q` built from them) get a turn."""
    if getattr(adapter, "work_email", False) and personal_email(identity.get("email")):
        identity = {**identity, "email": None}
    if several := [k for k in getattr(adapter, "single", ()) if isinstance(identity.get(k), list) and len(identity[k]) != 1]:
        identity = {**identity, **dict.fromkeys(several)}

    def first(ident):
        return next((v for v in adapter.accepts if all(ident.get(k) not in (None, "") for k in v)), None)
    found = first(identity)
    if found is None and getattr(adapter, "_stand_in", None):
        found = first(adapter.with_stand_in(identity))
    return found


def answer_of(provider_body: Any) -> plugins.Answer:
    """A parsed 2xx provider body as the answer an outcome plugin reads."""
    raw = json.dumps(provider_body).encode() if provider_body is not None else b""
    return plugins.Answer(status=200, headers={}, raw=raw, body=provider_body)


def _found_nothing(endpoint: dict, example: Any) -> bool:
    """Beside a status-only miss rule, a v2 row's `error` rule says what a 2xx that found nothing
    looks like, so an example it judges an error is the miss today's adapter expression read."""
    rule = endpoint.get("miss")
    return (is_v2(endpoint) and isinstance(rule, dict) and "status" in rule
            and not outcome.declares_miss(endpoint)
            and outcome.judge(endpoint, 200, example, answer=answer_of(example)).state == "error")


def verify(adapter: Adapter, contract: Contract, endpoint: dict, example: Any) -> tuple[bool, str]:
    """Fixture round-trip: `in` must reproduce the endpoint's own `test_request` from the contract's
    view of it, and `out` must fill every required core field from the example response (or the
    example must be a recognised miss). Anything else = not a candidate."""
    if not adapter.accepts or not adapter.out_map or not (
            adapter.miss or (is_v2(endpoint) and isinstance(endpoint.get("miss"), dict))):
        return False, "adapter incomplete"
    tr = endpoint.get("test_request") or {}
    # Reconstruct the identity from the test request through the adapter's own `in` map.
    ident: dict[str, Any] = {}
    tr_body = tr.get("body") or {}
    if isinstance(tr_body, list):
        tr_body = tr_body[0] if tr_body and isinstance(tr_body[0], dict) else {}
    doc = {"queryParams": tr.get("queryParams") or {}, "body": tr_body,
           "pathParams": tr.get("pathParams") or {}}
    for field_name, target in adapter.in_map.items():
        v = P.get_path(doc, target)
        if isinstance(v, list) and len(v) == 1 and not list_only(contract.identity_specs.get(field_name)):
            v = v[0]  # `domains: ["stripe.com"]` in the fixture is the scalar `company_domain`
        if v not in (None, ""):
            ident[field_name] = v
    if adapter.test_identity:  # the fixture's identity is stated, because `in` builds a value (a URL) rather than copying one
        ident = dict(adapter.test_identity)
    ident, variant = canonical_identity(contract, ident)
    if variant is None or adapter_accepts(adapter, ident) is None:
        return False, "test_request does not express an accepted identity variant"
    q, b = adapter.to_upstream(ident)
    if isinstance(b, list):
        b = b[0] if b else {}
    for k, v in (tr.get("pathParams") or {}).items():
        if k in {t.split(".", 1)[1] for t in adapter.in_map.values() if t.startswith("pathParams.")} and str(q.get(k)) != str(v):
            return False, f"in: pathParams.{k} → {q.get(k)!r}, test_request has {v!r}"
    for k, v in (tr.get("queryParams") or {}).items():
        if k in {t.split(".", 1)[1] for t in adapter.in_map.values() if t.startswith("queryParams.")} and str(q.get(k)) != str(v):
            return False, f"in: queryParams.{k} → {q.get(k)!r}, test_request has {v!r}"
    for k, v in tr_body.items():
        # `in_expr` targets count only when they are built from the identity (a URL from a handle);
        # filter expressions carry defaults the fixture need not share.
        ident_names = set(contract.identity_specs)
        expr_targets = [t for t, e in (adapter.in_expr or {}).items()
                        if any(re.search(rf"\b{re.escape(n)}\b", e) for n in ident_names)]
        mapped = {t.split(".", 1)[1].split(".")[0] for t in list(adapter.in_map.values()) + expr_targets if t.startswith("body.")}
        if k in mapped and b.get(k) != v:
            return False, f"in: body.{k} → {b.get(k)!r}, test_request has {v!r}"
    if example is None:
        return False, "no example_response to verify `out` against"
    if adapter.is_miss(example, endpoint) or _found_nothing(endpoint, example):
        return True, "example is a miss; out unverified on a hit"
    core = adapter.from_upstream(example)
    missing = [k for k in contract.required_output if core.get(k) in (None, "")]
    if missing:
        return False, f"out: example lacks required {missing}"
    if adapter.row_map:
        if not contract.row_of:
            return False, "row: the contract has no row shape"
        if unknown := sorted(set(adapter.row_map) - set(contract.row_fields)):
            return False, f"row: fields outside the contract's row: {unknown}"
        # a saved example's truncation marker ("… 8 more item(s) truncated") is not a row
        rows = [r for r in core.get(contract.row_of) or [] if isinstance(r, dict)]
        if not rows or any(not any(r.get(k) for k in contract.row_needs) for r in rows):
            return False, f"row: every example row must fill one of {list(contract.row_needs)}"
    return True, ""


def _soft_targets(endpoint: dict) -> set[str]:
    """The provider parameters (`queryParams.location`, `body.include_domains`) the endpoint row
    marks `applied: soft`."""
    inp = endpoint.get("input") or {}
    body = inp.get("body") if isinstance(inp.get("body"), dict) else {}
    if isinstance(body.get("properties"), dict):
        body = body["properties"]
    return {f"{where}.{name}" for where, params in (("queryParams", inp.get("queryParams")), ("body", body))
            if isinstance(params, dict)
            for name, spec in params.items() if isinstance(spec, dict) and spec.get("applied") == "soft"}


def _soft_keys(adapter: Adapter, endpoint: dict, contract: Contract) -> tuple[str, ...]:
    """The adapter's own `soft:` keys plus each contract filter it sends into a parameter marked soft."""
    targets, filters = _soft_targets(endpoint), set(contract.filters or ())
    keys = list(adapter.soft)
    for k, target in adapter.in_map.items():
        if target in targets and k in filters:
            keys.append(k)
    for target, expr in (adapter.in_expr or {}).items():
        if target in targets:
            keys += [n for n in re.findall(r"[A-Za-z_]\w*", expr) if n in filters]
    return tuple(dict.fromkeys(keys))


def soft_unrouted(adapters: dict[str, Adapter], contracts: dict[str, Contract],
                  endpoints: dict[str, dict]) -> list[str]:
    """Parameters an endpoint row marks `applied: soft` that no contract filter is mapped into:
    the mark changes only what `catalog get` says, never a routed plan."""
    out = []
    for eid, ep in endpoints.items():
        targets = _soft_targets(ep)
        if not targets:
            continue
        ad, contract = adapters.get(eid), contracts.get(str(ep.get("capability") or ""))
        filters = set(contract.filters or ()) if contract is not None else set()
        routed = set()
        if ad is not None:
            routed |= {t for k, t in ad.in_map.items() if k in filters}
            routed |= {t for t, e in (ad.in_expr or {}).items() if set(re.findall(r"[A-Za-z_]\w*", e)) & filters}
        out += [f"{eid}: {t} is applied: soft but no contract filter maps into it; only catalog get shows it"
                for t in sorted(targets - routed)]
    return out


def soft_problems(adapters: dict[str, Adapter], contracts: dict[str, Contract],
                  capability_of: dict[str, str]) -> list[str]:
    """An adapter's `soft:` names only its contract's filter or scoping keys."""
    problems = []
    for eid, ad in adapters.items():
        contract = contracts.get(capability_of.get(eid) or "")
        if not ad.soft or contract is None:
            continue
        known = set(contract.filters or ()) | set(contract.scoping)
        if unknown := [k for k in ad.soft if k not in known]:
            problems.append(f"adapter {eid}: soft names {', '.join(unknown)}, not a filter or scoping key "
                            f"of {capability_of[eid]}")
    return problems


def load_routing(directory: Path, endpoints_by_id: dict[str, dict], read_yaml, read_example) -> tuple[dict[str, Contract], dict[str, Adapter]]:
    """Parse both files and verify every adapter against its endpoint's fixtures."""
    contracts = parse_contracts(read_yaml(directory / "contracts.yaml") or {})
    adapters = parse_adapters(read_yaml(directory / "adapters.yaml") or {})
    verified: dict[str, Adapter] = {}
    for eid, ad in adapters.items():
        ep = endpoints_by_id.get(eid)
        contract = contracts.get((ep or {}).get("capability") or "")
        if contract is not None:
            ad = Adapter(**{**ad.__dict__, "_filter_keys": tuple(contract.filters or ()),
                            "_row_of": contract.row_of if ad.row_map else "", "_row_needs": contract.row_needs,
                            "_row_urls": tuple(k for k, spec in contract.row_fields.items() if spec.get("format") == "url"),
                            "_row_max": {k: spec["maxLength"] for k, spec in contract.row_fields.items() if "maxLength" in spec},
                            "_stand_in": contract.stand_in,
                            "_verdict": (contract.verdict_from, contract.verdict_words,
                                         contract.required_output, contract.verdict_map)
                            if contract.verdict_words else None})
        if ep is None or contract is None:
            verified[eid] = Adapter(**{**ad.__dict__, "verified": False, "verify_note": "unknown endpoint or no contract"})
            continue
        ok, note = verify(ad, contract, ep, read_example(ep))
        additional = []
        for capability in ad.additional_capabilities:
            extra = contracts.get(capability)
            # One adapter has one filter mapping. Different filter contracts need separate adapters.
            if ok and extra is not None and extra.filters == contract.filters:
                extra_ok, _ = verify(ad, extra, ep, read_example(ep))
                if extra_ok:
                    additional.append(capability)
        verified[eid] = Adapter(**{**ad.__dict__, "verified": ok, "verify_note": note,
                                   "verified_capabilities": tuple(additional), "soft": _soft_keys(ad, ep, contract)})
    if unread := row_filter_fields_unread(contracts, verified, endpoints_by_id, read_example):
        # A field no provider's row carries would filter nothing, silently.
        raise ValueError("row_filters name fields no verified adapter's example row carries: " + "; ".join(unread))
    return contracts, verified


def row_filter_fields_unread(contracts: dict[str, Contract], adapters: dict[str, Adapter],
                             endpoints_by_id: dict[str, dict], read_example) -> list[str]:
    """`row_filters` fields of a contract without a `row` (its rows are the providers' own) that
    no verified routed adapter's example answer carries in any row of the list output."""
    out = []
    for cap, contract in contracts.items():
        if not contract.row_filters or contract.row_of:
            continue
        lists = [k for k, spec in contract.output.items() if (spec or {}).get("type") == "array"]
        seen: set[str] = set()
        wanted = {f for rf in contract.row_filters for f in rf.fields}
        for eid, ad in adapters.items():
            ep = endpoints_by_id.get(eid)
            if not ad.verified or (ep or {}).get("capability") != cap:
                continue
            try:
                core = ad.from_upstream(read_example(ep))
            except Exception:  # noqa: BLE001 - an adapter that cannot read its example shows no fields
                continue
            for row in (r for k in lists for r in (core.get(k) or []) if isinstance(r, dict)):
                seen |= {f for f in wanted if P.get_path(row, f) not in (None, "", [], {})}
        out += [f"{cap}.{rf.key}: {f}" for rf in contract.row_filters for f in rf.fields if f not in seen]
    return out
