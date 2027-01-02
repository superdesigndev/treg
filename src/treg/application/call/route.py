"""Routed endpoints — `POST /call/treg.<capability>`.

The router PICKS a child endpoint and runs it through the SAME call use case as any `/call/`:
each attempt is a full `execute_call` on a child `CallContext` whose `call_ref` is
`f"{parent}:r{n}"` — so its hold id, audit row, overflow rung, settle and cancellation
compensation are the ordinary ones, untouched. The parent assembles the answer: the contract's
core `output` (via the child's adapter), the child's `raw` body, and `_treg: {served_by, tried}`.

Fallback follows the overflow rules: on an ERROR (our 5xx/503, a vendor 5xx/429/402, or a vendor
424 Failed Dependency: what the provider depends on failed) the next candidate is tried, at most
three extra (two once the walk has run `ERROR_WALK_S`), idempotent contracts only (when every
request sent met a vendor rate limit, the call answers 429 with the provider's wait rather than 502); a caller-caused refusal (4xx)
stops at once — it would be the same 4xx everywhere — unless the endpoint's YAML declares that
status as its "no result" answer (`miss: {status: 404}`), which is a MISS. A declared
`not_found:` (the target itself does not exist) ends the call with that answer, or with an earlier
one already paid for. Child-local treg authorization failures and
platform vendor 401/403 responses are errors because another child may work. A MISS (2xx,
`adapter.miss`) tries the next candidate: the waterfall is ON by default (the endpoint's job is
to find the thing), and each attempt settles at its own price. `X-Treg-Route-Waterfall: 0` stops
at the first miss. `X-Treg-Route-Max-Cost` (default $1.00) bounds the call: a candidate is started
only while what was already charged plus its catalog estimate fits under it.

`X-Treg-Route-Verify` asks for one more call after a hit, the contract's `check` (an email find
checked by `treg.people.email.verify`). It is its own linked child `:v` with its own hold and
verdict, reported in `_treg.verification`; the find's answer is not altered. A check still pending
after the routed async wait keeps `pending: true`, its `call_id`, and the child's `async` poll
descriptor (`task_id` + poll endpoint) so the caller can resume; `cost_micro` is then the hold.
`X-Treg-Route-Verify: strict` checks every hit before it counts: one whose completed check says a
word in the contract's `check.reject` is a miss and the waterfall goes on, at most two more such
hits and at most three values checked in all, each find and each check at its own price. When none passes the call is a miss. A check that
could not run, is still pending or is unsure never rejects a hit. A route variant's rule with
`verify: strict` is stricter: a completed verdict outside the contract's `check.accept` (an email
that is not `valid`: catch-all, risky, unknown) is a miss too, within the same bounds. A caller's
`true` on such a call keeps that; a caller's `strict` is the looser one above.
`X-Treg-Route-Verify: name` is strict with another check, the contract's `check_name` (a phone
find: TrestleIQ has the person's name on the number, its owner or someone else on the same plan). That check needs a name: the one the
caller sent, or one looked up once as the child `:n`, whose cost is part of the first check's.

`X-Treg-Route-Ad-Hashes` adds a hit's email as ad-platform upload hashes in `_treg.ad_hashes`,
computed here at no charge; the find's answer is not altered.

When the caller sent a domain and the hit carries an email, `_treg.domain_match` (and
`X-Treg-Domain-Match`) says whether the mailbox domain matches. A LinkedIn-only child that returns
a former employer still counts as a hit and is billed; the flag discloses the mismatch.
`X-Treg-Route-Domain-Match: strict` (opt-in) makes such an off-domain hit weak: the waterfall goes
on, at most two more off-domain hits, each attempt at its own price, and the first off-domain
answer comes back unaltered only when no on-domain hit turns up.

On `treg.companies.enrich` asked by `name` alone, `_treg.name_match` says whether the returned
company name is the one asked (legal-form words, case, accents and punctuation aside), or that name
plus only `_BRAND_SUFFIX_WORDS` at the asked brand's own domain (`Uber Technologies, Inc.` at
uber.com for `Uber`). A hit naming
another company is weak: the waterfall goes on, at most two more such hits, each attempt at its own
price, and the first such answer comes back unaltered, marked, only when no hit names the company
asked. With the waterfall off it stays a hit and is only marked.

When the caller sent `limit` and the serving child (or a merge) returns more rows, every row stays
and `_treg.limit_exceeded` / `X-Treg-Limit-Exceeded` say so — paid rows are never trimmed.

`X-Treg-Route-Strict-Filters` also judges a list answer's rows by the contract's `row_filters`: a row
whose own field breaks a filter the caller sent leaves `output`, counted in `_treg.strict_filtered`
(`X-Treg-Strict-Filtered`), while `raw` keeps the child's body whole. The child settles at its own
price either way. A hit left with no row becomes a miss and the walk goes on: at most two more
providers, counted with the weak answers (one bound), each billed as usual. When nothing better
turns up, the first such answer comes back as the miss, its rows still in `raw`. An answer kept
as `weak` by `question_miss_bound` keeps that outcome even when the filters remove all its rows.
A row filter marked `always` (a date lower bound a provider cannot apply itself) works the same way
without the header.

`X-Treg-Route-Confirm` makes a hit count only once a second provider returns the same value of the
contract's `confirm` field: the waterfall goes on after an unconfirmed hit, each attempt at its own
price. The first provider's answer is returned either way, reported in `_treg.confirmation`; when
no second provider agrees, it comes back marked unconfirmed rather than as a miss.

`X-Treg-Route-Decisive` makes an answer count only when its verdict word is one the contract's
`verdict.decisive` lists (an email check: valid or invalid). Any other word (unknown, catch-all,
risky) sends the call on, at most two more providers, each at its own price, and a failed attempt
sends it on within the error bound;
the providers left are then asked in order of measured verdict quality (domain/catalog/routing/
quality.py) where it is known, in their price order where it is not. When none decides, the first
undecided answer comes back, reported in `_treg.decision`.

`X-Treg-Route-Quality` asks the whole plan in order of measured answer quality for the identity
sent (the same quality file, sliced by identity variant), the unrated behind in price order; it is
reported in `_treg.ordered_by`. `X-Treg-Route-Upgrade: <key>` re-asks this endpoint by that key
alone when the hit carries it (an email's answer naming a LinkedIn URL), as a linked routed child
`:u` ordered by quality; its answer replaces the first only when it is a hit about the same person,
reported in `_treg.upgrade`. Both are opt-in.

The parent's audit row names the child whose answer the caller received
(`CallRecord.served_call_ref`, from `answered_by` in `_run_routed`): the winning attempt's `:r<n>`
(for an async provider the submission: the finalizer archives the terminal answer under that ref,
read with `archive.load_terminal_responses`; the polls' own rows carry no archive link), an
upgrade's own served child `:u:r<m>`, under a merge the answer whose body is `raw` (not
`served_by`, the first contributor). It names a child only when that child's body is the `raw`
returned, including a provider's own miss body. A failure or miss without a body names none,
nor does an answer the router wrote itself (a declared-miss status, a failed async task, a non-JSON
body), nor an answer over `SERVED_CHECK_MAX`, nor one whose JSON value the router cannot verify
after re-serialization (a rounded number, a repeated key), nor a pending call's submission
ticket (the answer later filed under that ref is not what was delivered), nor an answer an overflow
aggregator served (its row shares the child's ref with the direct attempt's). So NULL means no
usable link was recorded, not that no answer was served; rows written before 0127 are NULL too.
Review credit (`route_summary.credited`) is a separate decision and stays the latest successful
attempt.
"""

from __future__ import annotations


import asyncio
import base64
import hashlib
import json
import math
import re
import logging
import string
import time
import unicodedata
from collections import Counter
from collections.abc import Callable
from contextlib import nullcontext
from datetime import UTC, datetime
from decimal import Decimal
from dataclasses import dataclass, field, replace
from urllib.parse import urlencode

import httpx

from ... import audit, call_variant, jsontext
from .. import call_events
from ...config import get_settings
from ...infra.db import session_maker
from ...domain import asynctasks as asynctasks_rules
from ...domain.capacity.routes_view import view as overflow_routes_view
from ...domain.capacity.view import view as capacity_view
from ...domain.capacity.marks import spends_balance
from ...domain.capacity.signatures import classify as classify_capacity, is_exhausting
from ...domain import plugins
from ...domain import money as ledger
from ...domain.money import settlement as settlement_basis
from ...domain.catalog import outcome as catalog_outcome
from ...domain.catalog import params
from ...domain.catalog import results as catalog_results
from ...domain.catalog import stats as endpoint_stats
from ...domain.catalog import store as catalog_store
from ...domain.catalog.routing import ad_hashes
from ...domain.catalog.routing import paths as P
from ...domain.catalog.routing import row_filters
from ...domain.catalog.routing import x_operators
from ...domain.catalog.routing import health as health_rules
from ...domain.catalog.routing import quality as route_quality
from ...domain.money import with_margin
from ...domain.catalog.routing.contracts import (canonical_identity, default_prefer, declared_miss, declared_not_found, split_values,
                                                 flags_off, invalid_identity)
from ...domain.catalog.routing.plan import (
    ERROR_WALK_S, MAX_ERROR_FALLBACKS, Candidate, Plan, candidates_for, cost_at, ignored_filters, miss_charge_micro, miss_units, rank,
    sampled_provider_allowed, unscoped,
)
from ... import oauth_providers
from .. import asynctasks as async_task_app
from ...domain.governance import access as access_policy
from ...domain.connections import authorization as connection_authorization
from . import admission, async_bridge, keyslots
from .authorize import catalog_denial, catalog_exclusion
from . import sponsored as sponsored_call
from . import allowance as allowance_runtime
from . import idempotency
from . import suppression_answer
from . import route_health
from . import route_rules as route_rules_app
from . import cost as call_cost
from .team_config import TeamConfig
from .intake import _tag_telemetry
from .resolve import (CAPACITY_RETRY_AFTER_S, CatalogCredentials, QueryValues, _anonymous_offer,
                      _anonymous_refusal, _body_refusal, _host_of, _own_key_providers, catalog_own_target,
                      _parameter_refused, _query_refusal, param_check_refuses, would_refuse)
from .settle import close_deferred
from .types import (SUPPRESSION_REFUSALS, AuthorizationFailed, CallContext, CallFailure, GatewayFailed,
                    ResolutionFailed, UpstreamResponse)

log = logging.getLogger("treg.route")
_endpoint_observation_reader: endpoint_stats.EndpointObservationReader | None = None


def configure_endpoint_observation_reader(reader: endpoint_stats.EndpointObservationReader) -> None:
    """Bind bootstrap's shared process cache to routed planning."""
    global _endpoint_observation_reader
    _endpoint_observation_reader = reader


def clear_endpoint_observation_reader(reader: endpoint_stats.EndpointObservationReader) -> None:
    """Unbind only the reader owned by the lifespan that is stopping."""
    global _endpoint_observation_reader
    if _endpoint_observation_reader is reader:
        _endpoint_observation_reader = None


_route_quality_reader: route_quality.RouteQualityReader | None = None


def configure_route_quality_reader(reader: route_quality.RouteQualityReader | None) -> None:
    """Bind the measured verdict quality `X-Treg-Route-Decisive` orders by; None = price order."""
    global _route_quality_reader
    _route_quality_reader = reader


async def _route_quality(capability: str) -> route_quality.Snapshot | None:
    if _route_quality_reader is None:
        return None
    try:
        return await _route_quality_reader.get(capability)
    except Exception:  # quality only orders the fallback; no data keeps price order
        log.warning("route quality unavailable", exc_info=True)
        return None


async def _observed_stats(endpoint_ids: list[str]) -> endpoint_stats.ObservationSnapshot:
    """Read advisory routing evidence without making the request wait for its DB aggregate."""
    reader = _endpoint_observation_reader
    if reader is None:
        return {}
    try:
        return await reader.get_many(endpoint_ids)
    except Exception:
        log.warning("endpoint stats unavailable for routed plan", exc_info=True)
        return {}

WATERFALL_HEADER = "x-treg-route-waterfall"
MAX_COST_HEADER = "x-treg-route-max-cost"
# Body keys an agent sends to page; a routed call refuses them unless its contract declares one.
_PAGING_KEYS = frozenset({"page", "offset", "cursor", "next_cursor", "page_token", "after", "skip", "start"})
_CURSOR_PREFIX = "trg1."


def _question_key(given: dict) -> str:
    """The question a cursor pages: the body without its cursor. Another question gets a 422."""
    rest = {k: v for k, v in given.items() if k != "cursor"}
    return hashlib.sha256(json.dumps(rest, sort_keys=True, default=str).encode()).hexdigest()[:16]


def _issue_cursor(endpoint_id: str, value, given: dict) -> str:
    raw = json.dumps({"e": endpoint_id, "v": value, "q": _question_key(given)}, separators=(",", ":"))
    return _CURSOR_PREFIX + base64.urlsafe_b64encode(raw.encode()).decode().rstrip("=")


def _read_cursor(ep: dict, token, given: dict) -> tuple[str, object]:
    """(endpoint id, provider page value) from a cursor treg issued for this question, else a 422."""
    def refuse(why: str):
        return ResolutionFailed("catalog_parameter_invalid", status_code=422, parameter="cursor", rule="cursor",
                                detail={"error": "route_cursor_invalid", "endpoint_id": ep["id"], "message":
                                        f"{why} Send `cursor` exactly as the previous answer's output.next_cursor "
                                        "returned it, with the same body otherwise. Nothing was charged."})
    if not isinstance(token, str) or not token.startswith(_CURSOR_PREFIX):
        raise refuse("This is not a cursor treg issued; a provider's own token goes to that provider directly.")
    try:
        packed = token[len(_CURSOR_PREFIX):]
        data = json.loads(base64.urlsafe_b64decode(packed + "=" * (-len(packed) % 4)))
        cat = catalog_store.load()
        eid, value, key = cat.id_of(data["e"]), data["v"], data["q"]
    except (ValueError, KeyError, TypeError) as exc:
        raise refuse("The cursor is damaged.") from exc
    adapter = cat.adapters.get(eid)
    # The serving row answers this routed tool as its own capability or as one it is verified for.
    serves = (adapter is not None and ep["capability"] in
              ((cat.by_id.get(eid) or {}).get("capability"), *adapter.verified_capabilities))
    if key != _question_key(given) or not serves or not adapter.paging:
        raise refuse("The cursor belongs to another question: the body changed since the page it came from.")
    return eid, value


def _resume_at(adapter, query: dict, body, value) -> None:
    """Put the provider's page token where the adapter's `paging` says, over anything `to_upstream` wrote."""
    path = next(iter(adapter.paging.values()))
    P.set_path({"queryParams": query, "body": body}, path, value if path.startswith("body.") else str(value))


def _next_cursor(cand, provider_cursor, given: dict) -> str | None:
    """The treg cursor for the page after this answer, when its provider gave one treg can carry."""
    ok = isinstance(provider_cursor, (str, int)) and provider_cursor != "" and len(str(provider_cursor)) <= CURSOR_MAX
    return _issue_cursor(cand.endpoint["id"], provider_cursor, given) if ok else None
PREFER_HEADER = "x-treg-route-prefer"
EXCLUDE_HEADER = "x-treg-route-exclude"
MIN_RESULTS_HEADER = "x-treg-route-min-results"
MERGE_HEADER = "x-treg-route-merge"
STRICT_FILTERS_HEADER = "x-treg-route-strict-filters"
VERIFY_HEADER = "x-treg-route-verify"
CONFIRM_HEADER = "x-treg-route-confirm"
DECISIVE_HEADER = "x-treg-route-decisive"
QUALITY_HEADER = "x-treg-route-quality"
UPGRADE_HEADER = "x-treg-route-upgrade"
COMPLETE_HEADER = "x-treg-route-complete"
DOMAIN_MATCH_HEADER = "x-treg-route-domain-match"
AD_HASHES_HEADER = "x-treg-route-ad-hashes"
ROUTE_HEADER = call_variant.ROUTE_HEADER   # `X-Treg-Route: pro`, or `<endpoint_id>:pro` (or `flash`)
_DROP_FROM_CHILD = frozenset({b"content-length", b"content-type", b"transfer-encoding", b"idempotency-key",
                              b"host",
                              # the child's answer is parsed here: the relay then asks for identity
                              b"accept-encoding"})
_CALLER_FAULT = frozenset({400, 401, 403, 404, 405, 409, 422})
_CANDIDATE_LOCAL_FAILURES = frozenset({"tool_access_denied", "policy_denied", "capability_pinned",
                                       "org_endpoint_quota_exceeded"})
_QUOTA_REFUSALS = frozenset({"org_endpoint_quota_exceeded"})
_UNANSWERED = frozenset({"read_timeout", "connect_failed"})  # the provider gave no answer
_GLOBAL_REFUSALS = frozenset({"insufficient_balance", "free_credit_excludes_video",
                              "tag_spend_cap_reached", "end_user_spend_cap_reached", "platform_daily_cap_reached",
                              "member_spend_cap_reached", "daily_cap_reached"}) | SUPPRESSION_REFUSALS
# An answer withheld for the opt-out list ends the whole routed call, free (enforce mode only).
_ENDS_ROUTE = frozenset({"opted_out_answer"})
# Enforce mode: a child asked with a value another child's answer gave (the check, its name lookup,
# the upgrade) also ends the call when its own request names a listed person.
_ENDS_ROUTE_FROM_ANSWER = _ENDS_ROUTE | {"opted_out"}
# treg's own transient refusals for the whole team (or tag), answered before any hold: every
# candidate on treg's key meets the same busy money queue or the same unreadable spend ceiling.
_TEAM_BUSY = frozenset({"money_admission_timeout", "money_statement_timeout", "team_backpressure",
                        "platform_cap_unavailable", "tag_budget_unavailable",
                        "member_spend_cap_unavailable"})


SPONSOR_REFUSALS = frozenset({"sponsored_refused", "sponsored_unavailable"})


MAX_TEAM_BUSY_TRIES = 2  # candidates asked while the team's own money queue or budget read is busy
MAX_WEAK_FALLBACKS = 2   # extra providers asked after a thin-but-real answer (see min_results)
CHEAP_RETRY_MICRO = 10_000  # ≤ 1¢: a per_call provider cheap enough to be asked after another's 4xx
ROUTED_ASYNC_WAIT_SECONDS = 60


def _platform_header_refusal(exc: CallFailure) -> str | None:
    """The header (`headers.<name>`) a child's treg-key request guard refused, or None: a
    `platform_request` header pin is about one provider, never about the job."""
    if (exc.kind == "catalog_parameter_invalid" and exc.rule == "platform"
            and (exc.parameter or "").startswith("headers.")):
        return exc.parameter
    return None


def _over_ceiling(held: int | None, remaining: int) -> str:
    """The skip note for a child its own reserve refused: the hold that did not fit (the adapted
    request's price with margin) and the ceiling left, so a caller can size the ceiling."""
    if not isinstance(held, int):
        return "would exceed max cost"
    return f"would exceed max cost: would hold ${ledger.usd(held):g}, ${ledger.usd(max(0, remaining)):g} left"


def _free_stop(ep: dict, over_cap: tuple[Candidate, CallFailure], tried: list[Attempt]) -> dict:
    """What a free routed call that stopped at a dearer provider tells its caller: that provider, its
    price, and the paid call that goes on from there without asking again whom it already asked."""
    cand, exc = over_cap
    detail = exc.detail
    price, cap = detail["estimated_cost_usd"], detail["free_call_max_usd"]
    asked = _providers_asked(tried)
    head = (f"No free provider had an answer. The next one costs about ${price:g}" if asked
            else f"This request can cost ${price:g}")
    paid = (f"Paid call: `{ep['id']}` without `:free`, with the headers in `paid_retry` to skip providers already asked."
            if asked else sponsored_call.paid_call(ep["id"]))
    fewer = (" Asking for fewer results may keep it free."
             if sponsored_call.fewer_rows_fit(cand.endpoint, round(cap * 1_000_000))
             else "")
    return {"stopped_before": {"provider": cand.endpoint["provider"], "estimated_cost_usd": price,
                               "free_call_max_usd": cap},
            "paid_retry": _paid_retry(ep, asked),
            "message": f"{head}; a free call covers up to ${cap:g}. {paid}{fewer}"}


def _free_limit_stop(ep: dict, refused: CallFailure, tried: list[Attempt]) -> dict:
    """Keep the miss and explain why the route could not ask every provider."""
    scope = refused.detail.get("limit_scope")
    stop = {"message": f"Free routing stopped before every provider could be asked. {refused.detail['message']}"}
    if scope:
        stop["limit_scope"] = scope
    if refused.retry_after_s:
        stop["retry_after_s"] = refused.retry_after_s
    if refused.status_code == 429 and scope != "concurrency":
        stop["paid_retry"] = _paid_retry(ep, _providers_asked(tried))
        stop["message"] += " A paid call with the headers in `paid_retry` skips providers already asked."
    return stop


def _providers_asked(tried: list[Attempt]) -> list[str]:
    return list(dict.fromkeys(t.provider for t in tried if t.outcome != "skipped"))


def _paid_retry(ep: dict, asked: list[str]) -> dict:
    return {"endpoint_id": ep["id"], **({"headers": {"X-Treg-Route-Exclude": ",".join(asked)}} if asked else {})}


def _free_on_failure(cand: Candidate) -> bool:
    """A candidate worth asking after another provider's 4xx: it bills nothing for a rejected request
    (per_success or per_result pricing, a free endpoint, the org's own key) or so little (≤ 1¢ per call) that a
    repeated mistake costs less than failing the caller — scrapers answer 400 for their own outages."""
    if cand.tier == "credential" or not cand.price_micro:
        return True
    if (cand.endpoint.get("cost") or {}).get("type") in ("per_success", "per_result"):
        return True
    return cand.price_micro <= CHEAP_RETRY_MICRO


def _describes_subject(contract, field_name: str) -> bool:
    """An optional list of strings in the output (a company's keywords, technologies or listed
    emails): it describes the one subject, so it is not a result row."""
    spec = (getattr(contract, "output", None) or {}).get(field_name) or {}
    return not spec.get("required") and (spec.get("items") or {}).get("type") == "string"


def _bar_fields(contract) -> list[str]:
    """The output fields the generic completeness bar counts (`complete_skips` left out)."""
    skips = set(getattr(contract, "complete_skips", ()) or ())
    return [k for k in contract.output if k not in skips]


def _filled(contract, core: dict) -> int:
    """How many of the fields the completeness bar counts an answer carries."""
    return sum(1 for k in _bar_fields(contract) if core.get(k) not in (None, "", [], {}))


def _thin(contract, core: dict) -> str | None:
    """`X-Treg-Route-Complete`: why an answer is too thin to end the route, else None. The
    contract's `complete` fields when it names them, else more than half of its output."""
    if contract.complete:
        missing = _missing(contract.complete, core)
        return f"no {', '.join(missing)}" if missing else None
    n = _filled(contract, core)
    total = len(_bar_fields(contract))
    return f"{n} of {total} output fields" if 2 * n < total else None


def _read_required_fields(ep: dict, contract, given: dict) -> tuple[str, ...]:
    """Take `required_fields`, an option and no part of the question, out of the body: the output
    fields the caller cannot do without. Refused before anything is planned or held where the
    contract offers none: an agent must not believe a field was looked for."""
    declared = {*contract.identity_specs, *(contract.filters or {})} if contract else set()
    if "required_fields" not in given or "required_fields" in declared:
        return ()
    raw = given.pop("required_fields")
    if raw is None or raw == []:
        return ()
    offered = contract.required_fields if contract else ()
    if not offered:
        owned = sorted(f"treg.{cap}" for cap, c in catalog_store.load().contracts.items() if c.required_fields)
        raise ResolutionFailed("catalog_parameter_invalid", status_code=422, rule="unsupported", detail={
            "error": "route_required_fields_unsupported", "endpoint_id": ep["id"],
            "message": f"required_fields works only on {', '.join(owned)}. Nothing was charged."})
    if not isinstance(raw, list) or any(f not in offered for f in raw):
        raise ResolutionFailed("catalog_parameter_invalid", status_code=422, rule="unsupported", detail={
            "error": "route_required_fields_unsupported", "endpoint_id": ep["id"],
            "message": f"required_fields must be a list of any of: {', '.join(offered)}. Nothing was charged."})
    return tuple(dict.fromkeys(raw))


def _missing(fields: tuple[str, ...], core: dict) -> list[str]:
    return [k for k in fields if core.get(k) in (None, "", [], {})]


def _can_answer_fully(contract, adapter) -> bool:
    """`X-Treg-Route-Complete` ranking: an adapter that cannot map what a complete answer carries
    can only ever give a thin one, so it is asked after every adapter that can do better."""
    if contract.complete:
        return all(k in adapter.out_map for k in contract.complete)
    fields = _bar_fields(contract)
    return 2 * len(set(adapter.out_map) & set(fields)) >= len(fields)


def _complete_order(contract, ranked: list) -> list:
    """`X-Treg-Route-Complete` order: within each credential tier, adapters that can answer fully
    first. A team's own key stays ahead of a platform call that maps more fields, as `rank` put it;
    the sort is stable, so price order holds inside each group."""
    def tier(c) -> int:
        return 0 if c.tier in ("tool", "credential") else 1 if c.tier == "anonymous" else 2
    return sorted(ranked, key=lambda c: (tier(c), not _can_answer_fully(contract, c.adapter)))


def _rows(contract, core: dict) -> int:
    """How many results a hit holds: the length of its longest list output, leaving out lists that
    describe the one subject (`_describes_subject`)."""
    return max((len(v) for k, v in core.items()
                if isinstance(v, list) and not _describes_subject(contract, k)), default=1)


_UNRESERVED = frozenset(string.ascii_letters + string.digits + "-._~")
_DEFAULT_PORT = {"http": "80", "https": "443"}


def _is_link(key: str) -> bool:
    """An identity key whose value is a link (a domain, a URL, a profile handle), not free text."""
    return key in _DOMAIN_IDENTITY_KEYS or key == "url" or key.endswith(("_url", "_handle"))


def _is_name(key: str) -> bool:
    """An identity key that holds a name: free text, compared by its words."""
    return key == "name" or key.endswith("_name")


def _url_subject(value, *, path_only: bool = False) -> str:
    """A URL as one comparable string, per RFC 3986 (section 6.2.2): scheme and host lower-cased (the
    path, query and fragment keep their case: `/Team` and `/team` are two tenants), a
    port read as a number and dropped only when it is the scheme's default (none given reads as
    https; `http://a:80` and `https://a:443` are `http://a` and `https://a`, one site), escaped
    unreserved characters decoded; then without the scheme, `www.` and a trailing slash. The path,
    query and fragment stay: on a shared host they name the tenant. `path_only` drops the query and
    fragment too (a LinkedIn page is its path)."""
    text = str(value).strip()
    m = re.match(r"([a-z][a-z0-9+.-]*)://", text, re.I)
    scheme, text = (m[1].lower(), text[m.end():]) if m else ("https", text)
    authority, tail = re.match(r"([^/?#]*)(.*)", text, re.S).groups()
    host, port = re.fullmatch(r"(.*?)(?::(\d*))?", authority.rsplit("@", 1)[-1].lower()).groups()
    host = host[4:] if host.startswith("www.") else host
    port = str(int(port)) if port else None
    if port == _DEFAULT_PORT.get(scheme):
        port = None
    tail = re.sub(r"%([0-9a-fA-F]{2})",
                  lambda e: c if (c := chr(int(e[1], 16))) in _UNRESERVED else e[0].upper(), tail)
    path, rest = re.match(r"([^?#]*)(.*)", tail, re.S).groups()
    rest = "" if path_only or rest in ("?", "#") else rest
    return f"{host}{':' + port if port else ''}{path.rstrip('/')}{rest}"


def _words(value) -> tuple[str, ...]:
    """A name's words in order, case and accents folded: punctuation and spacing are formatting,
    a repeated word and the order of the words are not (`Johnson & Johnson` is not `Johnson`,
    `Lee Morgan Jordan` is not `Jordan Morgan Lee`). Only the combining
    diacritical marks Latin, Greek and Cyrillic letters carry as accents go; a kana voicing mark
    stays (`ガトー` is not `カトー`), and a composed and decomposed spelling still match. Any other
    combining mark belongs to its word: a Devanagari or Bengali vowel sign is a letter of the name
    (`कमला` is not `कमल`)."""
    text = unicodedata.normalize("NFKD", str(value)).casefold()
    text = unicodedata.normalize("NFC", "".join(c for c in text if not "\u0300" <= c <= "\u036f"))
    words = re.sub(r"[^\w\s]", lambda m: m[0] if unicodedata.category(m[0])[0] == "M" else " ", text).split()
    return tuple(words) or (text.strip(),)


def _subject(key: str, value):
    """A comparable form of an identity value: the profile handle for a LinkedIn URL, a normalised
    URL for any other link, a name's words, else the text itself. A site's link keeps the case of
    its path, which can name a tenant on a shared host; a profile link (`url`, `*_url`, `*_handle`)
    names an account, whose name the platforms read in any case (`facebook.com/MantraIndianFolsom`
    is `facebook.com/mantraindianfolsom`), so it compares case-folded."""
    if key == "linkedin_url" or key.endswith("_handle"):
        page = _url_subject(value, path_only=True) if "/" in str(value) else str(value).strip()
        return (P.linkedin_handle(page) or page).strip("/").casefold()
    if key in _DOMAIN_IDENTITY_KEYS:
        return _url_subject(value)
    if _is_link(key):
        return _url_subject(value).casefold()
    if _is_name(key):
        return _words(value)
    return str(value).strip().lower()


def _same_site(key: str, a, b) -> bool:
    """A company website or domain where one side names only the host: a caller's
    `stripe.com/about` and a provider's `https://stripe.com` name one company. Two pages on one host
    (`sites.google.com/view/acme`, `.../view/beta`) stay apart."""
    if key not in _DOMAIN_IDENTITY_KEYS or not (site := _site(a)) or site != _site(b):
        return False
    return site in (_subject(key, a), _subject(key, b))


def _site(value) -> str:
    """A link's host with its effective port: `https://a.example:443` and `a.example` are one
    site, `https://a.example:8443` another."""
    return re.match(r"[^/?#]*", _url_subject(value))[0]


_LOCALE_SEGMENT = re.compile(r"[a-z]{2}(?:[-_][a-z]{2})?", re.I)
_INDEX_SEGMENT = re.compile(r"(?:index|home|default)(?:\.[a-z0-9]+)?", re.I)


_TRACKING_PARAM = re.compile(r"utm_[a-z_]+|gclid|gbraid|wbraid|fbclid|msclkid|dclid|yclid|twclid|li_fat_id"
                             r"|mc_cid|mc_eid|_hsenc|_hsmi|igshid|ttclid", re.I)


def _untracked(url) -> str:
    """`https://notion.so/?utm_source=linkedin` -> `https://notion.so/`: a link without the query
    parameters that only say where a visitor came from (`utm_*`, `gclid`, `fbclid`, ...). Any other
    parameter stays, since on a shared host it can name a tenant (`?org=abc`)."""
    from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
    text = str(url).strip()
    parts = urlsplit(text if "://" in text else f"//{text}")
    if not parts.query:
        return text
    kept = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if not _TRACKING_PARAM.fullmatch(k)]
    out = urlunsplit(parts._replace(query=urlencode(kept)))
    return out if "://" in text else out.removeprefix("//")


def _tenant_of(domain, website) -> bool:
    """`website` is a page on the host `domain` names, not that site itself: a tenant of a hosting
    domain (`notion.so/acme-club-1ed8b` answered for `notion.so`), so another company. A locale
    segment first and an index page last are the site itself (`/en-us/`, `/index.html`,
    `/en-us/index.html`), and so are tracking parameters (`?utm_source=`); any other query or
    fragment names a page (`?org=abc`). A domain that names a page, or a website on another host,
    is not judged here."""
    site = _site(domain)
    if not site or site != _subject("domain", _untracked(domain)) or _site(website) != site:
        return False
    tail = _url_subject(_untracked(website))[len(site):]
    path, rest = re.match(r"([^?#]*)(.*)", tail, re.S).groups()
    segments = [s for s in path.split("/") if s]
    if segments and _LOCALE_SEGMENT.fullmatch(segments[0]):
        segments = segments[1:]
    if segments and _INDEX_SEGMENT.fullmatch(segments[-1]):
        segments = segments[:-1]
    # A query or fragment left once tracking parameters are gone names a tenant too (`?org=abc`)
    return bool(segments) or rest not in ("", "?", "#")


def _same(key: str, a, b) -> bool:
    """Two values name one subject: equal once normalised."""
    return _subject(key, a) == _subject(key, b)


def _compatible(key: str, a, b) -> bool:
    """Two values may name one subject: the same, a homepage and a page on its host, or a name whose
    words are all in the other (`Patrick Collison`, `Patrick J. Collison`)."""
    if _same(key, a, b) or _same_site(key, a, b):
        return True
    if _is_name(key):
        wa, wb = Counter(_words(a)), Counter(_words(b))
        return wa <= wb or wb <= wa
    return False


def _id_and_vanity(key: str, a, b) -> bool:
    """A LinkedIn page's numeric id and a vanity name: LinkedIn serves one page under both, so
    between two answers the pair neither contradicts nor confirms. Against the question it is
    unverified, so a single answer that pairs them waits for a second provider."""
    if key != "linkedin_url" and not key.endswith("_handle"):
        return False
    return _subject(key, a).isdigit() != _subject(key, b).isdigit()


@dataclass(frozen=True)
class _OtherSubject:
    """An answer about another subject than the one asked: every identifier it reports (`ids`), and
    those that name another subject than the caller did (`departs`)."""
    ids: dict
    departs: frozenset


def _departs(key: str, value, asked, sent: bool, parts: dict) -> bool:
    """The answer's value names another subject than the caller's. A value the caller sent must be
    matched (a homepage matches a page on its host). One the router derived from it only has to fit:
    `Mary Jane Johnson` split into `Mary` and `Johnson` is a guess, so `Mary Jane` and `Johnson`
    still ask about her. A full name joined from the name parts the caller sent (`parts`) keeps each
    whole: the answer's starts with every word of a sent first name and ends with every word of a
    sent last name, other words only between or past them (`Jordan Morgan Lee` for `Jordan` / `Lee`,
    never `Morgan Jordan Lee`, `Jordan Lee Morgan`, or `Jordan van der Meer` for `van Meer`;
    `Jean-Luc Martin` for `Jean-Luc` alone, never `Jean` or `Luc Jean`; `Sukarno` for `Sukarno` as
    a last name alone)."""
    if sent:
        return not _same(key, value, asked) and not _same_site(key, value, asked)
    if key == "full_name" and parts:
        words = _words(value)
        first, last = (_words(parts[k]) if parts.get(k) else () for k in _NAME_PARTS)
        return not (len(words) >= len(first) + len(last)
                    and words[:len(first)] == first and words[len(words) - len(last):] == last)
    return not _compatible(key, value, asked)


def _other_subject(contract, identity: dict, given: dict, core: dict) -> _OtherSubject | None:
    """The answer's subject when an identifier it reports differs from the one asked (an identity
    field the contract also returns), else None. A renamed profile reports its new handle, a wrong
    match someone else's: `_confirms` tells them apart by a second provider."""
    sent = {k for k, v in (given or {}).items() if v is not None and not (isinstance(v, str) and not v.strip())}
    ids = {k: core[k] for k in contract.output if k in contract.identity_specs and core.get(k) not in (None, "")}
    parts = {k: identity[k] for k in _NAME_PARTS if k in sent and identity.get(k) not in (None, "")}
    departs = frozenset(k for k in ids if identity.get(k) not in (None, "")
                        and _departs(k, ids[k], identity[k], k in sent, parts))
    return _OtherSubject(ids, departs) if departs else None


def _confirms(a: _OtherSubject, b: _OtherSubject) -> bool:
    """Two answers about another subject name the same one when nothing they both report
    contradicts (`_compatible`, `_id_and_vanity`; a name never does, since `IBM` and `International Business Machines
    Corporation` are one company), they report one identifier other than a site or a name part the
    same (a site is shared by a group's brands, a hospital and its foundation, a host's tenants; a
    first or last name by many people), and each one's departure from the question is backed by
    the other (`_backs`). A shared host, page or asked name never stands in
    for the new identity itself."""
    shared = a.ids.keys() & b.ids.keys()
    if not all(_is_name(k) or _compatible(k, a.ids[k], b.ids[k]) or _id_and_vanity(k, a.ids[k], b.ids[k])
               for k in shared):
        return False
    if not any(k not in _DOMAIN_IDENTITY_KEYS + _NAME_PARTS and _same(k, a.ids[k], b.ids[k]) for k in shared):
        return False
    return all(any(_backs(k, one, other) for k in one.departs) for one, other in ((a, b), (b, a)))


def _backs(key: str, one: _OtherSubject, other: _OtherSubject) -> bool:
    """`other` reports the identifier through which `one` departs with the same value. A first or
    last name is a split of the full name, which providers make differently, so a departure through
    one is backed by the same full name, not by the part: `Mary Jane` / `Johnson` and `Mary` /
    `Jane Johnson` both name `Mary Jane Johnson`, while a `John` shared by two full names backs
    nothing."""
    if key in _NAME_PARTS:
        full = one.ids.get("full_name"), other.ids.get("full_name")
        return None not in full and _same("full_name", *full)
    return key in other.ids and _same(key, one.ids[key], other.ids[key])


_DOMAIN_IDENTITY_KEYS = ("domain", "company_domain", "website")
_NAME_PARTS = ("first_name", "last_name")


def _ad_hashes(output: dict | None, field_name: str, outcome: str) -> dict:
    """`_treg.ad_hashes`: the hit's email hashed per ad platform, computed here at no charge; the
    child's answer is not altered. A miss, or a hit with no address in `field_name`, says why."""
    if outcome not in ("hit", "weak"):
        return {"hashed": False, "reason": "no_hit"}
    found = ad_hashes.hashes((output or {}).get(field_name))
    if found is None:
        return {"hashed": False, "reason": "no_email"}
    return {"hashed": True, **found}


def _email_domain_match(identity: dict, output: dict | None) -> bool | None:
    """True/False when the caller named a domain and the hit carries an email; else None.

    Same comparison call-events uses for `answer_flags.domain_match`. Disclose on `_treg` and
    `X-Treg-Domain-Match`; never alter the child's answer. A LinkedIn-only child often returns a
    former employer when the caller also sent a domain.
    """
    if not output:
        return None
    email = output.get("email")
    if not isinstance(email, str) or "@" not in email:
        return None
    asked = next((identity[k] for k in _DOMAIN_IDENTITY_KEYS if identity.get(k) not in (None, "")), None)
    if asked in (None, ""):
        return None
    asked_host = P.host(asked)
    got_host = P.host(email.rsplit("@", 1)[1])
    if not asked_host or not got_host:
        return None
    return got_host == asked_host


# Legal-form words a company name carries or drops without naming another company.
_LEGAL_FORM_WORDS = frozenset({
    "inc", "incorporated", "corp", "corporation", "co", "company", "llc", "lc", "llp", "lp", "pllc",
    "ltd", "limited", "plc", "gmbh", "ug", "ag", "kg", "sa", "sas", "sarl", "srl", "spa", "bv", "nv", "ab", "as",
    "asa", "oy", "oyj", "aps", "pte", "pty", "kk", "kft", "sro", "zoo",
})

_BRAND_SUFFIX_WORDS = frozenset({"technologies", "technology", "labs", "software"})
_OWN_DOMAIN_SUFFIX = re.compile(r"(?:com?\.)?([a-z]+)")


def _company_name_key(value) -> tuple[str, ...]:
    """A company name's distinctive words: `_words` (case, accents, punctuation folded) without a
    leading `the` or trailing legal-form words; a dotted legal form (`L.L.C.`, `S.A.`) is read as
    one word, and an apostrophe joins its word."""
    text = re.sub(r"['\u2019]", "", str(value))   # McDonald's is McDonalds, O'Reilly is OReilly
    text = re.sub(r"\b(?:[A-Za-z]\.){2,}", lambda m: m[0].replace(".", ""), text)
    words = list(_words(text))
    if len(words) > 1 and words[0] == "the":
        words = words[1:]
    while len(words) > 1 and words[-1] in _LEGAL_FORM_WORDS:
        words.pop()
    return tuple(words)


def _company_name_match(contract, given: dict, identity: dict, core: dict | None) -> bool | None:
    """`companies.enrich` asked by `name` alone: True when the returned name is the one asked, False
    when it names another company, None when not judged.

    A by-name child can answer with its best fuzzy match, a similarly named firm or a brand of a
    group, and the contract's miss rule (`name == null`) counts any named record as a hit. Judged
    only when `name` is the one identifier the caller sent: with a domain, website, LinkedIn page or
    email the lookup is keyed by that, and the returned name may be a trading or legal name. Two
    names match when their distinctive words (`_company_name_key`) are equal (`Stripe` / `stripe,
    LLC`), or when the returned name is the one asked followed only by `_BRAND_SUFFIX_WORDS` and the
    returned domain is the asked brand's own (`Uber` / `Uber Technologies, Inc.` at uber.com;
    `United` / `United Technologies` at utc.com is another firm). Any other extra word names another
    firm (`Berkshire Hathaway` / `Berkshire Hathaway HomeServices`), and so does a returned name
    shorter than the one asked (`Bell Labs` / `Bell`)."""
    if contract is None or contract.capability != "companies.enrich" or not core:
        return None
    sent = {k for k, v in (given or {}).items() if v not in (None, "") and v is not False}
    if "name" not in sent or sent & {"domain", "website", "email", "linkedin_url", "linkedin_handle"}:
        return None
    asked, got = identity.get("name"), core.get("name")
    if not isinstance(asked, str) or not isinstance(got, str) or not asked.strip() or not got.strip():
        return None
    brand, full = _company_name_key(asked), _company_name_key(got)
    if brand == full:
        return True
    if full[:len(brand)] != brand or not _BRAND_SUFFIX_WORDS.issuperset(full[len(brand):]):
        return False
    label, _, rest = (P.host(core.get("domain")) or "").partition(".")
    suffix = _OWN_DOMAIN_SUFFIX.fullmatch(rest)
    return label == "".join(brand) and suffix is not None and suffix[1] not in _BRAND_SUFFIX_WORDS


def _declared_miss(endpoint: dict, status: int, raw: bytes) -> bool:
    """See `routing.contracts.declared_miss`: the router and the arena read the `miss:` block
    through the same function, so a prospeo 400 INVALID_DATAPOINTS is an error in both."""
    if not declared_miss(endpoint, status, raw):
        return False
    if (endpoint.get("miss") or {}).get("when"):
        log.debug("declared miss by predicate on %s", endpoint.get("id"))
    return True


@dataclass(frozen=True)
class ChildOutcome:
    """How the router reads one child's answer, before any waterfall option is applied.

    `kind` is `declared_miss`, `not_found`, `rejected` (a 4xx the caller caused), `error`,
    `adapter_error` (the adapter threw on the body), `miss` or `hit`. A `miss` names its reasons
    in `why`; a `hit` carries the parsed body, the contract's core output and its row count.
    `answered` is False on a `miss` whose body shows the search never ran."""

    kind: str
    why: tuple[str, ...] = ()
    detail: str = ""
    doc: object = None
    core: dict = field(default_factory=dict)
    rows: int = 0
    answered: bool = True


def _tenant_answer(contract, adapter, identity: dict | None, core: dict) -> bool:
    """Asked for a site by its host alone (a domain, or a website at its root), an answer whose
    website is a page on that host is about a tenant of it (notion.so answered with a team hosted
    there), not the company asked; in any mode. Not judged: a caller who asked for the page itself
    (tracking parameters such as `utm_source` do not make a homepage a page), a child that cannot
    be sent the site (it looked the company up by another key, so its website is whatever page the
    provider keeps), or an answer that names the company asked: its LinkedIn page, or the name the
    caller sent. The provider's charge for a tenant answer stands, as for any answer the question
    rules out (`question_miss`)."""
    identity = identity or {}
    asked = identity.get("website") or identity.get("domain")
    website = core.get("website")
    if not asked or "website" not in contract.output or not isinstance(website, str):
        return False
    if not any({"domain", "website"} & set(v) for v in getattr(adapter, "accepts", ()) or ()):
        return False
    linkedin = identity.get("linkedin_url")
    if linkedin and core.get("linkedin_url") and _same("linkedin_url", linkedin, core["linkedin_url"]):
        return False
    if identity.get("name") and core.get("name") and _same("name", identity["name"], core["name"]):
        return False
    return _tenant_of(asked, website)


def child_outcome(endpoint: dict, contract, adapter, status: int, raw: bytes, *,
                  tier: str, identity: dict | None = None, judge_tenant: bool = True) -> ChildOutcome:
    """Classify one routed child's answer. Pure: reads only this checkout's catalog.
    `judge_tenant=False` skips the tenant-page rule (`_tenant_answer`) for an answer served through
    overflow: that child settles before the route classifies it, so a tenant miss would leave the
    caller paying for it even when the route then fails."""
    if _declared_miss(endpoint, status, raw):
        return ChildOutcome("declared_miss")
    if declared_not_found(endpoint, status, raw):
        return ChildOutcome("not_found")
    capacity_signal = classify_capacity(endpoint["provider"], status, body=raw)
    if tier == "platform" and is_exhausting(capacity_signal):
        # treg's own account is out of money or out of its period allowance: nothing about the
        # question, so the attempt is skipped like a rate-limited one, never the route's error.
        return ChildOutcome("account_exhausted", detail=capacity_signal.kind)
    temporary_capacity = capacity_signal is not None and capacity_signal.kind in ("burst", "unknown")
    platform_auth_failure = tier == "platform" and status in (401, 403)
    own_failure = health_rules.failure_body(endpoint["provider"], status, raw)
    # 405 and 410 Gone say the PROVIDER cannot serve this route (a discontinued endpoint answers
    # 410 to every request), whatever the caller sent: fall over as after a 5xx, paid providers too.
    # 424 Failed Dependency says what the provider itself depends on failed, not the request.
    if (400 <= status < 500 and status not in (402, 405, 408, 410, 424, 429)
            and not platform_auth_failure and not temporary_capacity and not own_failure):
        return ChildOutcome("rejected")
    if not 200 <= status < 300:
        return ChildOutcome("error")
    try:
        doc = json.loads(raw)
    except ValueError:
        doc = None
    try:
        core = adapter.from_upstream(doc) if doc is not None else {}
    except Exception as exc:  # noqa: BLE001 — adapter threw on provider response
        return ChildOutcome("adapter_error", detail=f"adapter.from_upstream failed: {exc}"[:120])
    # A miss is what the adapter's predicate says - OR a 2xx whose body does not carry the
    # contract's required core (a null `result` under a 200, an error task inside a 20000
    # envelope): the caller asked for the field and did not get it.
    empty_core = any(core.get(k) in (None, "", [], {}) for k in contract.required_output)
    try:
        is_miss = adapter.is_miss(doc) if doc is not None else True
    except Exception as exc:  # noqa: BLE001 — adapter threw on provider response
        return ChildOutcome("adapter_error", detail=f"adapter.is_miss failed: {exc}"[:120])
    # The provider's own `expect` success rule (a DataForSEO task status other than 20000 under
    # a 20000 envelope) says this request failed: not an answer, whatever the remains read as.
    upstream_failed = catalog_results.fails_expect(endpoint["id"], raw)
    judged = catalog_outcome.judge(endpoint, status, doc,
                                   answer=plugins.Answer(status=status, headers={}, raw=raw, body=doc))
    provider_error = judged.cause == "error"
    is_miss = is_miss or judged.cause == "no_content"
    off_question = False
    rule = getattr(contract, "question_miss", "")
    if rule and identity and doc is not None and not empty_core:
        try:
            off_question = bool(P.evaluate(rule, {**identity, **core}))
        except Exception as exc:  # noqa: BLE001 — a rule that cannot read this answer judges nothing
            log.debug("question_miss failed on %s: %s", endpoint.get("id"), exc)
    tenant = judge_tenant and _tenant_answer(contract, adapter, identity, core)
    if doc is None or is_miss or empty_core or upstream_failed or provider_error or off_question or tenant:
        why = tuple(name for name, on in (
            ("non_json", doc is None), ("adapter_miss", is_miss), ("empty_core", empty_core),
            ("expect_failed", bool(upstream_failed)), ("provider_error", provider_error),
            ("question_miss", off_question), ("tenant_page", tenant)) if on)
        return ChildOutcome(
            "miss", why=why, doc=doc, core=core if off_question else {},
            detail=f"provider reported failure: {upstream_failed}" if upstream_failed else "",
            # `provider_error` is not in this list: SerpApi and Hunter use an error rule's shape for
            # an honest empty answer too.
            answered=not upstream_failed and (doc is not None or status == 204))
    return ChildOutcome("hit", doc=doc, core=core, rows=_rows(contract, core))


CURSOR_MAX = 512  # chars of a provider cursor `output.next_cursor` carries; longer stays in `raw`
NAME_MAX_COST_MICRO = 50_000   # the most a name check spends to learn the person's name
DEFAULT_MAX_COST_MICRO = 1_000_000  # $1.00 per routed call unless the caller says otherwise — a runaway guard, not a budget


def free_only(get) -> bool:
    """Whether the call's options, read by `get`, ask that nothing be charged (`X-Treg-Route: free`)."""
    return (get(ROUTE_HEADER) or "").strip().lower() == call_variant.SPONSORED


@dataclass
class RouteOptions:
    waterfall: bool = True
    max_cost_micro: int | None = DEFAULT_MAX_COST_MICRO
    prefer: list[str] = field(default_factory=list)
    exclude: list[str] = field(default_factory=list)
    min_results: int = 1     # a hit with fewer rows than this is WEAK: keep looking, keep the best
    merge: bool = False      # union the rows of every attempt that returned some (list answers only)
    strict_filters: bool = False  # drop any candidate that cannot express a filter the caller sent
    verify: bool = False     # after a hit, run the contract's check (`X-Treg-Route-Verify`)
    verify_strict: bool = False  # a hit the check rejects is a miss (`X-Treg-Route-Verify: strict`)
    verify_name: bool = False  # strict, with the contract's `check_name` (`X-Treg-Route-Verify: name`)
    verify_accept: bool = False  # a variant rule's strict: a completed verdict outside the check's `accept` is a miss
    confirm: bool = False    # a hit needs a second provider's same answer (`X-Treg-Route-Confirm`)
    decisive: bool = False   # a hit needs a deciding verdict word (`X-Treg-Route-Decisive`)
    quality: bool = False    # ask providers in order of measured answer quality (`X-Treg-Route-Quality`)
    upgrade: str | None = None  # re-ask by this identity key when the hit carries it (`X-Treg-Route-Upgrade`)
    complete: bool = False   # only a full answer about the subject asked counts (`X-Treg-Route-Complete`, see `_complete_check`)
    required_fields: tuple[str, ...] = ()  # output fields an answer must carry to end the route (the body's `required_fields`)
    domain_strict: bool = False  # an off-domain email hit is weak (`X-Treg-Route-Domain-Match: strict`)
    ad_hashes: bool = False  # add the hit's email as ad-platform hashes (`X-Treg-Route-Ad-Hashes`)
    free_only: bool = False  # only children priced at $0, and nothing charged (`X-Treg-Route: free`, `:free`)
    route: str | None = None  # the route variant whose rules order the call (`X-Treg-Route`, `:pro`, `:flash`)
    route_default: bool = False  # `route` is `call_variant.DEFAULT_ROUTE` because the call named none
    verify_sent: bool = False  # the caller sent `X-Treg-Route-Verify`, which a variant rule's `verify` may only make stricter

    @classmethod
    def from_headers(cls, get, default_max_cost_micro: int | None = None) -> "RouteOptions":
        def _list(v):
            return [p.strip() for p in (v or "").split(",") if p.strip()]
        mc = get(MAX_COST_HEADER)
        try:
            max_cost = int(round(float(mc) * 1_000_000)) if mc else (
                default_max_cost_micro if default_max_cost_micro is not None else DEFAULT_MAX_COST_MICRO)
        except (ValueError, OverflowError) as exc:
            raise ResolutionFailed("catalog_parameter_invalid", status_code=400, rule="type",
                                   detail=f"{MAX_COST_HEADER} must be a USD number") from exc
        wf = str(get(WATERFALL_HEADER) or "").strip().lower()
        try:
            mr = max(1, int(get(MIN_RESULTS_HEADER) or 1))
        except ValueError as exc:
            raise ResolutionFailed("catalog_parameter_invalid", status_code=400, rule="type",
                                   detail=f"{MIN_RESULTS_HEADER} must be a whole number") from exc
        mg = str(get(MERGE_HEADER) or "").strip().lower()
        sf = str(get(STRICT_FILTERS_HEADER) or "").strip().lower()
        vf = str(get(VERIFY_HEADER) or "").strip().lower()
        cf = str(get(CONFIRM_HEADER) or "").strip().lower()
        dc = str(get(DECISIVE_HEADER) or "").strip().lower()
        ql = str(get(QUALITY_HEADER) or "").strip().lower()
        up = str(get(UPGRADE_HEADER) or "").strip()
        cp = str(get(COMPLETE_HEADER) or "").strip().lower()
        dm = str(get(DOMAIN_MATCH_HEADER) or "").strip().lower()
        ah = str(get(AD_HASHES_HEADER) or "").strip().lower()
        rv = str(get(ROUTE_HEADER) or "").strip().lower()
        if rv not in ("", *call_variant.ROUTE_VALUES):
            raise ResolutionFailed("catalog_parameter_invalid", status_code=400, rule="type",
                                   detail=f"X-Treg-Route must be one of {', '.join(call_variant.ROUTE_VALUES)}")
        free = free_only(get)
        if free:
            max_cost, rv = 0, ""
        if dm not in ("", "off", "false", "0", "no", "strict", "true", "1", "yes", "on"):
            raise ResolutionFailed("catalog_parameter_invalid", status_code=400, rule="type",
                                   detail=f"{DOMAIN_MATCH_HEADER} must be strict (or true, 1, yes, on) or off (or false, 0, no)")
        return cls(waterfall=wf not in ("0", "false", "no", "off"),
                   max_cost_micro=max_cost, prefer=_list(get(PREFER_HEADER)), exclude=_list(get(EXCLUDE_HEADER)),
                   min_results=mr, merge=mg in ("1", "true", "yes", "on"), strict_filters=sf in ("1", "true", "yes", "on"),
                   verify=vf in ("1", "true", "yes", "on", "strict", "name"), verify_strict=vf in ("strict", "name"),
                   verify_name=vf == "name",
                   confirm=cf in ("1", "true", "yes", "on"),
                   decisive=dc in ("1", "true", "yes", "on"), quality=ql in ("1", "true", "yes", "on"),
                   upgrade=up or None, complete=cp in ("1", "true", "yes", "on"), domain_strict=dm in ("strict", "true", "1", "yes", "on"),
                   ad_hashes=ah in ("1", "true", "yes", "on"), route=rv or None, verify_sent=bool(vf),
                   free_only=free)


class _Bytes:
    def __init__(self, data: bytes) -> None:
        self._data = data

    async def stream(self):
        yield self._data

    async def read(self) -> bytes:
        return self._data


@dataclass
class Attempt:
    endpoint_id: str
    provider: str
    outcome: str            # hit | weak | miss | not_found | error | rejected | skipped
    status: int | None
    charged_micro: int
    detail: str = ""
    ignored: tuple[str, ...] = ()  # filters the caller sent that this provider's adapter has no place for
    verification: dict | None = None  # the check that rejected this hit (`X-Treg-Route-Verify: strict`)
    answered: bool = True  # False on a `miss` that is a failure inside a 2xx (`ChildOutcome.answered`)

    def view(self) -> dict:
        return {"endpoint_id": self.endpoint_id, "provider": self.provider, "outcome": self.outcome,
                "status": self.status, "charged_micro": self.charged_micro, **({"detail": self.detail} if self.detail else {}),
                **({"ignored_filters": list(self.ignored)} if self.ignored else {}),
                **({"verification": self.verification} if self.verification else {})}


def _above(value: object, cap: int) -> bool:
    """A value above a provider's cap: a number, a string of ASCII digits, or a list of more than
    `cap` values (`max: {title: 10}`)."""
    if isinstance(value, list):
        return len(value) > cap
    if isinstance(value, str) and value.isascii() and value.isdigit():
        digits = value.lstrip("0")
        return len(digits) > len(str(cap)) or int(digits or "0") > cap
    return isinstance(value, (int, float)) and not isinstance(value, bool) and value > cap


def _require_list_sizes(ep: dict, identity_specs: dict, given: dict) -> None:
    """An identity list longer than its declared `maxItems` is one no provider takes, and each
    refusal would read as a miss: refused before anything is planned or held."""
    for name, spec in identity_specs.items():
        most, sent = spec.get("maxItems"), given.get(name)
        if most is not None and isinstance(sent, list) and len(sent) > most:
            raise call_cost._invalid(ep, f"body.{name}", "array_length",
                                     f"{ep['id']} takes at most {most} {name} in one call. Nothing was charged.")


def _require_ranges(ep: dict, filters: dict, given: dict) -> None:
    """A routed call's own filter that declares a range is, when the caller sends it, a whole number
    in that range read as a count is read (a JSON integer, or ASCII digits), or the routed call is
    refused before anything is planned or held."""
    for name, spec in (filters or {}).items():
        if "min" not in (spec or {}):
            continue
        value = (given or {}).get(name)
        if value not in (None, "") and not call_cost._whole(value, spec.get("max"), spec["min"]):
            bound = f"from {spec['min']} to {spec['max']}" if "max" in spec else f"of at least {spec['min']}"
            raise call_cost._invalid(ep, f"body.{name}", "range", f"{ep['id']} needs {name}: a whole number {bound}")


def _caps_count(expr: str, top: int) -> bool:
    found = re.fullmatch(r"at_most\(\s*[A-Za-z_]\w*\s*,\s*(\d+)\s*\)", expr.strip())
    return found is not None and int(found[1]) <= top


def _require_counts(ep: dict, candidates: list, filters: dict, given: dict) -> None:
    """A routed call's own filter that a candidate maps into its `reserve.rows` count is a whole
    number from 1 to that row's max when the caller sends it, or the routed call is refused before
    any candidate is held. A mapping that caps the count itself (`at_most(limit, 50)`) takes any whole
    number of at least 1. Neither the child nor the value is named."""
    tops: dict[str, int | None] = {}
    for e, ad, _v in candidates:
        rule = (e.get("reserve") or {}).get("rows") or {}
        if not rule.get("param"):
            continue
        param, top = rule["param"], int(rule["max"])
        target = "queryParams." + param.removeprefix("query.") if param.startswith("query.") else param
        expr = (ad.in_expr or {}).get(target)
        names = {k for k, t in ad.in_map.items() if t == target} | set(re.findall(r"[A-Za-z_]\w*", expr or ""))
        for name in names & set(filters or {}):
            tops.setdefault(name, None)
            if not (expr and _caps_count(expr, top)):
                tops[name] = top if tops[name] is None else min(top, tops[name])
    for name, top in sorted(tops.items()):
        value = (given or {}).get(name)
        if value not in (None, "") and not call_cost._whole(value, top):
            allowed = "of at least 1" if top is None else f"from 1 to {top}"
            raise call_cost._invalid(ep, name, "range", f"{ep['id']} needs {name}: a whole number {allowed}")


def _rows_left_out(contract, adapter, doc) -> bool:
    """Whether the adapter's transform of the list (`people: "platform_profiles(results)"`) left out
    rows the provider sent: its argument holds rows. A plain path (`people: results`) never drops
    one, so an empty list there is the provider's own empty answer."""
    name = _list_field(contract)
    m = re.fullmatch(r"\s*\w+\(\s*([A-Za-z_][\w.]*)\s*\)\s*", (adapter.out_map or {}).get(name) or "") if name else None
    if m is None or doc is None:
        return False
    try:
        sent = P.evaluate(m.group(1), doc)
    except Exception:  # noqa: BLE001 - an answer the path cannot read sent no rows
        return False
    return isinstance(sent, list) and len(sent) > 0


def _empty_output(contract) -> dict:
    """The contract's output shape for a miss / pending / no-core answer.

    Required array fields are `[]`, never `null`: the catalog types `results` / `people` / … as arrays,
    and callers (and the miss rule `results == []`) treat null as a broken response rather than an
    empty one. The list's companion `count` (integer) is `0`; every other scalar — including other integers
    such as `followers` — stays `null` so an all-miss is not a fabricated zero measurement.
    """
    out = {}
    for k, spec in contract.output.items():
        t = (spec or {}).get("type")
        if t == "array":
            out[k] = []
        elif t == "integer" and k == "count":
            out[k] = 0
        else:
            out[k] = None
    return out


def _list_field(contract) -> str | None:
    """The contract's ONE list-shaped required output (`people`, `companies`). Merging only makes
    sense for these: two answers to "this person's email" is a conflict, not a union."""
    for k in contract.required_output:
        if (contract.output.get(k) or {}).get("type") == "array":
            return k
    return None


def _norm_url(v: str) -> str:
    """Scheme, `www.` and trailing slashes are noise a provider adds or omits at will — two rows for
    one person differ by exactly that (`https://linkedin.com/in/ada` vs `www.linkedin.com/in/Ada/`)."""
    u = v.strip().lower()
    u = re.sub(r"^https?://", "", u)
    u = re.sub(r"^www\.", "", u)
    return u.rstrip("/")


def _row_key(row) -> str:
    """Dedup across PROVIDER-NATIVE rows, which share no schema. A profile URL is the only value
    two providers reliably agree on; a normalised name is the fallback, and a row with neither is
    kept (dropping it would silently lose an answer we already paid for)."""
    if not isinstance(row, dict):
        return ""
    for path in ("linkedin_url", "profileUrl", "url", "linkedinUrl", "profile_url"):
        v = row.get(path)
        if isinstance(v, str) and v.strip():
            return _norm_url(v)
    urls = row.get("URLs")
    if isinstance(urls, dict) and isinstance(urls.get("linkedin"), str):
        return _norm_url(urls["linkedin"])
    name = row.get("fullName") or row.get("full_name") or row.get("name") or " ".join(
        str(row.get(k) or "") for k in ("firstname", "lastname")).strip()
    return re.sub(r"[^a-z0-9]+", "", str(name).lower()) if name else ""


def _adapter_uses_limit(adapter) -> bool:
    """True when the adapter forwards `limit` (directly or through an expression). A child that
    never sees limit answers at its own page size; that is disclosed after the fact, not ranked."""
    used = set(adapter.in_map) | {
        n for e in (adapter.in_expr or {}).values() for n in re.findall(r"[A-Za-z_]\w*", e)
    }
    return "limit" in used


def _long_cursor(output: dict | None, adapter, merged: bool) -> tuple[dict | None, dict | None]:
    """A `next_cursor` longer than CURSOR_MAX leaves `output` and is named on `_treg` instead.
    A provider token the router cannot page with serves only a direct call to the provider, which
    reads it from `raw`, where it stays whole (icypeas: an 18 KB token, twice). A treg cursor stays."""
    cursor = (output or {}).get("next_cursor")
    if not isinstance(cursor, str) or len(cursor) <= CURSOR_MAX or cursor.startswith(_CURSOR_PREFIX):
        return output, None
    path = (adapter.out_map.get("next_cursor") if adapter is not None and not merged else None)
    return {**output, "next_cursor": None}, {"chars": len(cursor), **({"in_raw": path} if path else {})}


def _limit_exceeded_note(*, asked: int, returned: int, served_by: str, merged: bool, adapter) -> dict:
    """Honest disclosure when a routed answer carries more rows than the caller asked for."""
    if merged:
        why = "merged answers exceeded the asked limit"
    elif adapter is not None and not _adapter_uses_limit(adapter):
        why = f"{served_by} does not accept limit"
    else:
        why = f"{served_by} returned more rows than asked"
    return {"asked": asked, "returned": returned, "why": why}


def _merge_rows(field: str, answers: list[tuple], limit: int | None = None):
    """Union in ATTEMPT order — the ranking of the provider that answered first leads, later
    providers append what they add. The caller already paid for every one of these rows
    (`spent` sums every attempt), so discarding them is pure waste. `limit` is accepted for
    call-site clarity but never applied: excess is disclosed on `_treg.limit_exceeded` instead."""
    del limit  # kept in the signature so call sites stay readable; never trim paid rows
    seen, out = set(), []
    for _cand, _doc, core, _raw in answers:
        for r in (core.get(field) or []):
            k = _row_key(r)
            if k and k in seen:
                continue
            if k:
                seen.add(k)
            out.append(r)
    return out


def _strict_rows(contract, identity: dict, given: dict, core: dict, strict: bool) -> tuple[dict, dict | None]:
    """`core` without the list rows that break a filter the caller sent (`contract.row_filters`;
    only those marked `always` unless `strict`), and what was removed; `(core, None)` when no declared filter was sent."""
    field_name = _list_field(contract)
    rows = core.get(field_name) if field_name else None
    if not isinstance(rows, list):
        return core, None
    sent = {k for k, v in given.items() if v not in (None, "") and v is not False}
    result = row_filters.apply(tuple(f for f in contract.row_filters if strict or f.always), identity, sent, rows, datetime.now(UTC).date())
    if result is None:
        return core, None
    out = {**core, field_name: result.rows}
    if "count" in contract.output and core.get("count") == len(rows):
        out["count"] = len(result.rows)   # a row count, not the provider's total of matches
    return out, result.note()


def _strict_detail(note: dict, strict: bool) -> str:
    return (("strict filters" if strict else "filters") + " removed every row: "
            + ", ".join(f"{k} {n}" for k, n in note["by"].items()) + "; raw keeps them")


def _sum_strict_notes(notes: list[dict]) -> dict | None:
    if not notes:
        return None
    by: dict[str, int] = {}
    for n in notes:
        for k, v in n["by"].items():
            by[k] = by.get(k, 0) + v
    unchecked = sum(n.get("unchecked", 0) for n in notes)
    return {"removed": sum(n["removed"] for n in notes), "kept": sum(n["kept"] for n in notes), "by": by,
            **({"unchecked": unchecked} if unchecked else {}), "in_raw": True}


def _declaration_refusal(e: dict, adapter, identity: dict, variant) -> tuple[str, str, str] | None:
    """(child parameter, rule, reason) the adapter's request for this identity breaks, by the
    check the child runs on every tier before a hold, else None. Sent in refuse mode, the child's
    400 would read as the caller's fault and end the routed call, so the plan drops the child
    instead; in log mode the child stays and the drop is logged. A request the adapter cannot build
    is left to the run, which records it."""
    try:
        query, body = adapter.to_upstream(identity, variant)
    except Exception:  # noqa: BLE001
        return None
    return _query_refusal(e, QueryValues(tuple(query.items()))) or _body_refusal(e, _child_body(e, body))


def _priced_by_limit(adapter, table: list) -> bool:
    """Whether a price table multiplies the field this adapter fills from `limit`: the hold grows
    with the rows asked for. Other multiplied tables keep their ceiling price, and their routing order."""
    sized = {path for path, expr in (adapter.in_expr or {}).items() if re.search(r"\blimit\b", expr)}
    sized |= {path for key, path in (adapter.in_map or {}).items() if key == "limit"}
    sized |= {f"query.{path.removeprefix('queryParams.')}" for path in sized if path.startswith("queryParams.")}
    return any(isinstance(row, dict) and row.get("times") in sized for row in table)


def _mapped_table_price(cat, ep: dict, adapter, variant, identity: dict | None) -> tuple[int | None, int | None]:
    """The hold and any numeric miss minimum at the rate the mapped request selects."""
    table = (ep.get("price") or {}).get("table")
    if (not table or (any(row.get("times") for row in table) and not _priced_by_limit(adapter, table))
            or "money" in (ep.get("reserve") or {}) or "worst_case" in (ep.get("settle") or {})):
        return None, None
    if identity is None:
        identity = {**dict.fromkeys(variant, "…"), "limit": 1}
    try:
        query, body = adapter.to_upstream(identity, variant)
    except Exception:  # noqa: BLE001 - the walk records an adapter failure
        return None, None
    raw = _child_body(ep, body)
    consumed = set(re.findall(r"{(\w+)}", ep.get("path") or ""))
    data = settlement_basis.request_evidence(list(query.items()), raw, path_names=consumed)
    try:
        call_cost.require_request(ep, data)
        call_cost.require_rates(ep, cat)
        call_cost.require_rows(ep, data, raw)
        call_cost.require_entities(ep, data)
        hold, _, _, terms = call_cost.price(ep, cat, data)
    except ResolutionFailed:
        return None, None
    units = miss_units(ep)
    return hold, call_cost.miss_units_micro(terms, units) if units is not None else None


def quote_child(cat, ep: dict, adapter, variant, identity: dict | None = None) -> tuple[int | None, int]:
    """Platform price and miss charge for a routed request, or a one-row public quote."""
    cv = cat.cost_view(ep.get("cost"), ep["provider"])
    price = units_micro = None
    if adapter is not None:
        price, units_micro = _mapped_table_price(cat, ep, adapter, variant, identity)
    if price is None:
        price = cost_at(cv, identity, adapter)
    return price, miss_charge_micro(cv, identity, adapter, price, endpoint=ep, units_micro=units_micro)


async def build_plan(ep: dict, identity_given: dict, caller, options: RouteOptions, *,
                     probe: bool = False, credentials: CatalogCredentials | TeamConfig | None = None,
                     sponsored: tuple[str, ...] | None = None,
                     rule_decision: "RuleDecision | None" = None, route: str | None = None,
                     end_user: bool = False) -> Plan:
    """Candidates for this org: adapters that accept the identity, own keys first, exhausted
    providers dropped, ranked by expected cost per hit. Reads only; nothing reserved. `probe`: this
    plan will be run, so it may take a failing child's probe turn (`route_health.probe`); a
    preview never does. `sponsored`: a sponsored call's children (`sponsored.routed_children`), the
    only candidates, each on treg's key. `route`: the routed tool the candidates are asked under, so
    those the member's tool access refuses are left out; without one (an arena's plan) each is called
    by itself later and refused there."""
    cat = catalog_store.load()
    contract = cat.contracts.get(ep["capability"])
    if contract is None:
        raise ResolutionFailed("target_not_found", status_code=404, detail=f"{ep['id']} has no contract")
    identity, variant = canonical_identity(contract, identity_given)
    sample_percentages = get_settings().route_provider_sample_percentages
    if variant is None:
        raise ResolutionFailed("route_no_candidate", status_code=422, detail={
            "error": "identity_incomplete", "endpoint_id": ep["id"],
            "message": f"{ep['id']} needs exactly one identity variant in the JSON body: "
                       + " | ".join("{" + ", ".join(v) + "}" for v in contract.identity),
            "variants": [list(v) for v in contract.identity]})
    identity = split_values(contract, identity)
    raw, dropped = candidates_for(contract, cat.for_capability(ep["capability"]), cat.adapters, identity)
    if sponsored is not None:
        raw = [(e, ad, v) for e, ad, v in raw if e["id"] in sponsored]
    elif options.free_only:
        zero = set(catalog_store.zero_price_children(ep))
        raw = [(e, ad, v) for e, ad, v in raw if e["id"] in zero]
        dropped = [d for d in dropped if d["endpoint_id"] in zero]
    # A provider that caps a filter (`max: {limit: 8}`) or the values of a list (`max: {title: 10}`)
    # is skipped for a request above the cap rather than answering less than was asked; the drop says so.
    capped = []
    for e, ad, v in raw:
        over = [f"at most {m} {k}" if isinstance(identity.get(k), list) else f"{k} <= {m}"
                for k, m in (getattr(ad, "filter_max", None) or {}).items() if _above(identity.get(k), m)]
        if over:
            dropped.append({"endpoint_id": e["id"], "why": "needs " + ", ".join(over)})
        else:
            capped.append((e, ad, v))
    raw = capped
    _require_counts(ep, raw, contract.filters, identity_given)
    fitting = []
    would: dict[str, tuple[str, str]] = {}
    for e, ad, v in raw:
        if not (refused := _declaration_refusal(e, ad, identity, v)):
            fitting.append((e, ad, v))
        elif param_check_refuses():
            dropped.append({"endpoint_id": e["id"], "why": f"needs {refused[0]}: {refused[2]}"})
        else:
            would[e["id"]] = refused[0], refused[1]
            fitting.append((e, ad, v))
    raw = fitting
    scoped = []
    for e, ad, v in raw:
        if missing := unscoped(ad, contract, identity):
            dropped.append({"endpoint_id": e["id"], "why": f"cannot scope by {', '.join(missing)}; "
                            "it would answer the same for any value"})
        else:
            scoped.append((e, ad, v))
    raw = scoped
    ids = [e["id"] for e, _, _ in raw]
    stats = await _observed_stats(ids)
    own: set[str] = set()
    own_tools: set[str] = set()
    tool_hosts: set[str] = set()  # hosts the team registered a tool for (a row on another host is not covered)
    restricted = route is not None and access_policy.restricted(caller)
    if restricted and ids and sponsored is None:
        if credentials is None:
            async with session_maker() as db:
                credentials = await CatalogCredentials.load(db, caller.org_id, plan_only=True)
    elif ids and caller.org_id is not None and sponsored is None:
        from sqlalchemy import select as _select
        from ...models import Tool
        # Reuse preloaded credentials without checking out a DB session in batch previews.
        async with (nullcontext() if credentials is not None else session_maker()) as db:
            services = {e["provider"] for e, _, _ in raw}
            # tier 1: a tool the team REGISTERED for the provider's host (their credential,
            # their ACLs) — the ladder would pick it anyway; the ranking must know it is free.
            hosts = {}
            for service in services:
                prov = oauth_providers.get(service)
                if prov is not None and prov.base_url:
                    hosts.setdefault(_host_of(prov.base_url), service)
            if hosts or any(e.get("host") for e, _, _ in raw):
                tool_hosts = ({t.host for t in credentials.tools} if credentials is not None else
                              set((await db.execute(
                                  _select(Tool.host).where(Tool.org_id == caller.org_id))).scalars().all()))
                own_tools = {hosts[h] for h in tool_hosts if h in hosts}
            # no skip for a provider with a team tool: a row on another of its hosts is not
            # covered by that tool, so the team's own key must still be found for it. A public
            # provider has nothing to connect: a same-named secret is not its credential.
            own = await _own_key_providers(
                {s for s in services if getattr(oauth_providers.get(s), "auth_kind", "") != "public"},
                caller.org_id, db, credentials=credentials)
    # A `false` flag asks for nothing (`contents: false` is the default answer), so it is not sent.
    given = {k for k, v in (identity_given or {}).items() if v not in (None, "") and v is not False}
    cands: list[Candidate] = []
    would_drop: list[dict] = []
    for e, ad, v in raw:
        st = stats.get(e["id"]) or {}
        anonymous = _anonymous_offer(e, caller.org) is not None
        tier = (
            # a row on an approved second host (Lever EU) is the team's tool only on that host, as
            # resolve calls it there; any other row is called on the provider's main host
            "tool" if (e.get("host") in tool_hosts if _second_host(e) else e["provider"] in own_tools) else
            "credential" if e["provider"] in own else
            "anonymous" if anonymous else
            "platform"
        )
        if restricted:
            provider = oauth_providers.get(e["provider"])
            if end_user and provider is not None and provider.auth_kind == "oauth":
                tier = "credential"
            elif sponsored is None and provider is not None and provider.base_url:
                methods = connection_authorization.select_endpoint_methods(e, "")
                probe_query = None
                try:
                    mapped_query, _ = ad.to_upstream(identity, v)
                    probe_query = QueryValues(tuple(mapped_query.items()))
                except Exception:  # noqa: BLE001
                    probe_query = None
                try:
                    tool, secret, _ = await catalog_own_target(
                        e, provider, methods, caller, None, credentials, query=probe_query)
                except ResolutionFailed as exc:
                    if exc.kind != "tool_access_denied":
                        raise
                    dropped.append({"endpoint_id": e["id"], "access": True, "why": exc.detail})
                    continue
                if tool is not None:
                    tier = "tool"
                elif secret is not None:
                    tier = "credential"
            if tier != "tool" and (why := catalog_denial(caller, e, tier, route)):
                dropped.append({"endpoint_id": e["id"], "access": True, "why": why})
                continue
        if found := would.pop(e["id"], None):
            would_drop.append({"endpoint_id": e["id"], "parameter": found[0], "rule": found[1], "tier": tier})
        direct_exhausted = tier == "platform" and keyslots.all_exhausted(
            e["provider"], e["id"], metered=spends_balance((e.get("cost") or {}).get("type")))
        overflow_route = None
        if (direct_exhausted and get_settings().overflow_mode == "on"
                and not getattr(caller.org, "platform_overflow_disabled", False)):
            overflow_route = next(iter(overflow_routes_view.for_endpoint(e["id"])), None)
        price, miss = quote_child(cat, e, ad, v, identity) if tier == "platform" else (0, 0)
        if overflow_route is not None:
            # The aggregator settles on its own envelope or its reserve, not on the direct row's
            # count: one priced per call bills an empty answer too, one priced per result
            # reports no rows and charges nothing for it.
            price = overflow_route.agg_price_micro
            miss = price if getattr(overflow_route, "agg_unit", "call") == "call" else 0
        ignored = ignored_filters(ad, contract, identity, given)
        hard = ignored_filters(ad, contract, identity, given, soft=False)
        c = Candidate(endpoint=e, adapter=ad, variant=v, tier=tier, price_micro=price, hit_rate=st.get("hit_rate"),
                      ok_rate=st.get("ok_rate"), p50_ms=st.get("p50_ms"), last_ok_days=st.get("last_ok_days"),
                      p95_ms=st.get("p95_ms"),
                      exhausted=direct_exhausted and overflow_route is None,
                      note=(f"direct account exhausted; overflow via {overflow_route.aggregator}"
                            if overflow_route is not None else ""),
                      ignored=ignored, hinted=tuple(k for k in ignored if k not in hard), miss_micro=miss)
        if catalog_store.paused(e):
            dropped.append({"endpoint_id": e["id"], "why": f"{e['provider']} is paused on this deployment"})
            continue
        if (tier == "platform" and e.get("platform_auth") == "anonymous"
                and getattr(oauth_providers.get(e["provider"]), "auth_kind", "") == "public"):
            # a keyless row the anonymous tier did not take: say why, never "no key" for a keyless API
            dropped.append({"endpoint_id": e["id"], "why": f"{e['provider']} {_anonymous_refusal(e, caller.org)}"})
            continue
        if tier == "platform" and not cat.platform_eligible(e):
            dropped.append({"endpoint_id": e["id"], "why": "not platform-eligible and no own key"})
            continue
        if tier == "platform" and not get_settings().platform_key_for(e["provider"]):
            # priceable, but this deployment holds no key for the provider: the child would answer
            # "no credential" (a 404 the router must not treat as the caller's fault).
            dropped.append({"endpoint_id": e["id"], "why": f"no {e['provider']} key on this deployment and no own key"})
            continue
        if tier == "platform" and not sampled_provider_allowed(
                e["provider"], sample_percentages, org_id=caller.org_id,
                capability=ep["capability"], identity=flags_off(contract, identity)):
            dropped.append({"endpoint_id": e["id"], "why": "not selected for this routed request"})
            continue
        if c.exhausted:
            dropped.append({"endpoint_id": e["id"], "why": "treg's account for this provider is exhausted right now"})
        cands.append(c)
    if options.required_fields:
        # A provider that cannot map a required field can never end the route: asking it only costs.
        kept = []
        for c in cands:
            if missing := [k for k in options.required_fields if k not in c.adapter.out_map]:
                dropped.append({"endpoint_id": c.endpoint["id"], "why": f"cannot return {', '.join(missing)}"})
            else:
                kept.append(c)
        cands = kept
    if options.strict_filters:
        # The caller would rather get nothing than a LOOSER answer: a candidate that cannot express
        # a filter it sent is dropped, not ranked last. The drop names the filters and what the
        # adapter DOES take, so an agent can re-ask with an identity a geo-aware child accepts.
        kept = []
        for c in cands:
            if c.ignored:
                wants = " | ".join("{" + ", ".join(a) + "}" for a in c.adapter.accepts)
                hard = [k for k in c.ignored if k not in c.hinted]
                why = "; ".join(([f"cannot express {', '.join(hard)}"] if hard else [])
                                + ([f"applies {', '.join(c.hinted)} only as a hint"] if c.hinted else []))
                dropped.append({"endpoint_id": c.endpoint["id"], "strict": True,
                                "why": f"{why} (X-Treg-Route-Strict-Filters); it takes {wants}"})
            else:
                kept.append(c)
        cands = kept
    # A contract's `strict` filter applies even when the caller omits the strict-filters header.
    if contract and (must := {k for k, s in (contract.filters or {}).items()
                              if (s or {}).get("strict") and identity_given.get(k) not in (None, "")}):
        kept = []
        for c in cands:
            if missing := sorted(must & set(c.ignored or ())):
                dropped.append({"endpoint_id": c.endpoint["id"], "strict": True,
                                "why": f"cannot express {', '.join(missing)}, which the contract requires when sent"})
            else:
                kept.append(c)
        cands = kept
    would_drop += [{"endpoint_id": eid, "parameter": found[0], "rule": found[1], "tier": "none"}
                   for eid, found in would.items()]
    health = await _apply_health(cands, dropped, probe=probe, exclude=options.exclude,
                                 max_cost_micro=options.max_cost_micro)
    # One decision per call: the run resolves it before planning (`rule_decision`), so its check,
    # its order, its header and its event all come from the same snapshot of the rule set.
    decision, fallback, meta = rule_decision or resolve_rules(contract, identity_given, options)
    rule = decision.rule if decision else None
    route_rule: dict[str, str] = {}
    if options.route:
        route_rule["route_variant"] = options.route
        if options.route_default:
            route_rule["route_variant_default"] = "true"
        if fallback or decision is None or options.prefer:
            route_rule["route_variant_fallback"] = "header" if options.prefer else "default"
    if decision is not None:
        route_rule["route_rules_version"] = str(decision.version)
        # The company fields the decision saw, so the parent event records those rather than a
        # table swapped in mid-call (call_events.emit drops its own lookup when these ride along).
        route_rule.update({k: v for k, v in meta.items() if k in call_events.LOOKUP_KEYS})
    if rule is not None:
        route_rule["route_rule"] = rule.id

    leading_filters = {k for k in given if (contract.filters.get(k) or {}).get("leads")}

    def ordered(prefer):
        out = rank(cands, prefer=prefer, exclude=options.exclude,
                   given=given, derive=contract.derive, one_subject=contract.one_subject,
                   caller_prefer=bool(options.prefer), last=contract.ask_last, leading_filters=leading_filters)
        return _complete_order(contract, out) if options.complete else out

    orders: dict[str, list[str]] = {}
    max_hops = None
    if options.prefer:
        ranked = ordered(options.prefer)
    else:
        default = default_prefer(contract, identity)
        ranked = ordered(default)
        orders["default"] = _endpoints(ranked)
        if rule is not None:
            ruled = ordered([*rule.order, *(p for p in default if p not in rule.order)])
            orders["rule"] = _endpoints(ruled)
            ranked = ruled
            max_hops = rule.max_hops
    if max_hops is not None:
        route_rule["route_max_hops"] = str(max_hops)
    return Plan(contract=contract, identity=identity, variant=variant, candidates=ranked, dropped=dropped,
                route_rule=route_rule, orders=orders, would_drop=would_drop, health=health,
                max_hops=max_hops)


_GUARDED_TIERS = ("platform", "anonymous")   # a team's own key is never skipped or reordered for health


async def _apply_health(cands: list[Candidate], dropped: list[dict], *, probe: bool,
                        exclude: list[str] = (), max_cost_micro: int | None = None) -> dict[str, str]:
    """Read the short-window health of every treg-paid child and act on it (`route_health`).
    `on`: a failing child is dropped unless it takes this call's probe turn or nothing else would
    be left, a slow one ranks after the healthy ones of its tier. `observe`: only reported.
    Returns the verdicts that are not `ok`, by endpoint id."""
    mode = route_health.mode()
    excluded = {p.lower() for p in exclude}
    askable = [c for c in cands if c.endpoint["provider"].lower() not in excluded and not c.exhausted]
    guarded = [c for c in askable if c.tier in _GUARDED_TIERS]
    # "Something else to ask" counts only what the cost ceiling lets the walk start.
    affordable = [c for c in askable if max_cost_micro is None or (c.price_micro or 0) <= max_cost_micro]
    if mode == "off" or not guarded:
        return {}
    tallies = await route_health.read([c.endpoint["id"] for c in guarded])
    limits = route_health.thresholds()
    verdicts: dict[str, str] = {}
    failing: list[tuple[Candidate, health_rules.Tally]] = []
    for c in guarded:
        tally = tallies.get(c.endpoint["id"], health_rules.Tally())
        v = health_rules.verdict(tally, limits)
        if v == health_rules.OK:
            continue
        verdicts[c.endpoint["id"]] = v
        if mode != "on":
            continue
        if v == health_rules.FAILING:
            failing.append((c, tally))
        else:
            c.health = v
    if not failing:
        return verdicts
    failing_ids = {id(c) for c, _ in failing}
    kept = sum(1 for c in affordable if id(c) not in failing_ids)
    rest = []
    for c, tally in failing:
        if probe and await route_health.probe(c.endpoint["id"]):
            verdicts[c.endpoint["id"]] = "probe"   # asked where it ranks, to see whether it is back
            kept += any(c is a for a in affordable)
        else:
            rest.append((c, tally))
    for c, tally in rest:
        if kept == 0 and any(c is a for a in affordable):
            c.health = health_rules.FAILING        # nothing else to ask: kept, last
            continue
        cands.remove(c)
        dropped.append({"endpoint_id": c.endpoint["id"], "health": health_rules.FAILING,
                        "why": f"failing right now: {tally.failed} of its last {tally.calls} routed calls failed"})
    return verdicts


class _ChildTimedOut(Exception):
    """A routed child ran past its cancellation deadline (`_child_timeout_s`)."""


async def _bounded(deadline: float | None, awaitable):
    """Await within the child's deadline (loop time), in this task: contextvars and the child's
    own cancellation compensation run as on any cancelled call."""
    if deadline is None:
        return await awaitable
    try:
        async with asyncio.timeout_at(deadline) as bound:
            return await awaitable
    except TimeoutError:
        if bound.expired():
            raise _ChildTimedOut() from None
        raise


def _child_bound_s(cand: Candidate) -> float | None:
    """The child's time bound: what its health counts as slow (past half of it) and, for a
    synchronous child, when it is cancelled (`_child_timeout_s`). None when the bound is off."""
    s = get_settings()
    return health_rules.child_timeout_s(s.route_child_timeout_s, s.call_timeout_s, cand.p95_ms)


def _child_timeout_s(cand: Candidate) -> float | None:
    """When the child is cancelled; None for an async child, which still counts slow by its bound.
    Once the provider accepts a submission its task row and hold belong to that task (202 pending,
    the worker settles), so the child must never be cancelled after it."""
    return None if cand.endpoint.get("async") else _child_bound_s(cand)


def _refund_errors(errored: list, pending: list, spent: int) -> int:
    """An incomplete miss bills the misses, never an answer that failed on the way: each billed
    `error` attempt's deferred hold is released, and what is left charged is returned."""
    for attempt, ref in errored:
        if attempt.charged_micro and _unbill(pending, ref):
            spent -= attempt.charged_micro
            attempt.charged_micro = 0
    return spent


def _errored(errored: list, call_ref: str, attempt: Attempt) -> Attempt:
    errored.append((attempt, call_ref))
    return attempt


def _kept_view(held: tuple, tried: list, marks: Callable[[dict, str], dict]) -> dict:
    """`_treg.kept` on a pending 202: the answer already charged, which the 202 would otherwise drop."""
    cand, doc, output, _ = held
    served = cand.endpoint["id"]
    attempt = next(t for t in reversed(tried)
                   if t.endpoint_id == served and t.outcome in ("hit", "weak", "miss"))
    return {"served_by": served, "provider": cand.endpoint["provider"], "outcome": attempt.outcome,
            **({"detail": attempt.detail} if attempt.detail else {}), **marks(output, attempt.outcome),
            "output": output, "raw": doc}


def _billed_miss(adapter, doc) -> bool:
    """The adapter's `billed_miss` holds on this answer; a rule that cannot read it holds nothing."""
    try:
        return doc is not None and adapter.is_billed_miss(doc)
    except Exception:  # noqa: BLE001 - an unreadable answer is a plain miss
        return False


def _unbill(pending: list, call_ref: str) -> bool:
    """The caller pays nothing for this child: its deferred hold, if it left one, is released with
    the others rather than settled (`close_deferred` closes each exactly once), its overflow
    child's (`{call_ref}:overflow`) too. True when it had one."""
    found = False
    for item in pending:
        if item.call_id in (call_ref, f"{call_ref}:overflow") and item.billable:
            item.billable = False
            found = True
    return found


async def _close_quietly(response: UpstreamResponse) -> None:
    try:
        await response.close()
    except Exception:
        log.debug("closing a timed-out child response failed", exc_info=True)


def _note_health(cand: Candidate, child: CallContext, *, failed: bool, slow: bool,
                 team: int | None = None) -> None:
    """Count a treg-paid child's answer toward its short-window health (`route_health`). A local
    refusal or an archived answer says nothing about the provider now, so neither counts. `team`:
    a failure one team's own request can cause, counted only once other teams share it."""
    if cand.tier not in _GUARDED_TIERS or not child.reached_provider or child.cached:
        return
    try:
        route_health.note(cand.endpoint["id"], failed=failed, slow=slow, team=team)
    except Exception:
        log.warning("route health note failed", exc_info=True)


def _provider_failed(cand: Candidate, child: CallContext, response: UpstreamResponse,
                     raw: bytes) -> tuple[bool, int | None]:
    """Whether a child's answer counts against its provider's health, and the team to keep the
    failure under when its own request can cause it. A down status counts, and treg's own key
    refused (a 401, or a 403 the provider's declared rule names, that the capacity system does not
    read). The provider's declared own-failure body counts under the caller's team. A team's own
    key is never judged."""
    provider, status = cand.endpoint["provider"], response.status
    if health_rules.failed_status(status):
        return True, None
    if health_rules.failure_body(provider, status, raw):
        return True, child.input.caller.org_id
    return (cand.tier == "platform" and child.credential_tier == "platform"
            and health_rules.key_refused(provider, status, raw)
            and classify_capacity(provider, status, response.raw_headers, body=raw) is None), None


def _endpoints(cands) -> list[str]:
    return [c.endpoint["id"] for c in cands]


def _child_body(ep: dict, body) -> bytes:
    """The JSON body a child call sends: none on a method that takes none."""
    return json.dumps(body).encode() if ep["method"] in ("POST", "PUT", "PATCH") and body is not None else b""


def _child_input(parent, ep: dict, query: dict[str, str], body: dict,
                 remaining_micro: int | None = None, route: tuple[tuple[str, str], ...] = ()) -> object:
    """A child's request: none of the parent's routing options, only `route` and, when given, the
    unspent ceiling in place of the parent's total. The child validates its resolved,
    margin-inclusive reservation; advisory candidate prices cannot authorize spend."""
    from .types import CallInput
    payload = _child_body(ep, body)
    has_body = bool(payload)
    headers = [(k, v) for k, v in parent.input.raw_headers if k.lower() not in _DROP_FROM_CHILD]
    if remaining_micro is not None:
        ceiling = f"{remaining_micro // 1_000_000}.{remaining_micro % 1_000_000:06d}"
        route = ((MAX_COST_HEADER, ceiling), *route)
    if has_body:
        headers += [(b"content-type", b"application/json"), (b"content-length", str(len(payload)).encode())]
    items = tuple(query.items())
    options = replace(parent.input.options, idempotency_key=None, route=tuple(route))
    return CallInput(method=ep["method"], raw_rest=ep["id"], raw_headers=tuple(headers), query_items=items,
                     raw_query=urlencode(items), body=_Bytes(payload), caller=parent.input.caller,
                     origin=parent.input.origin, client=parent.input.client, options=options,
                     catalog_only=True, routed_child=True,
                     route=parent.input.route or parent.endpoint_id,
                     sponsored=(replace(parent.input.sponsored, route=parent.endpoint_id)
                                if parent.input.sponsored is not None else None))


# A routed call parses each child's answer, so it holds the whole of it, as settlement does: an
# anonymous or own-key child would otherwise stream any size into memory.
ROUTED_BODY_MAX = 8 * 1024 * 1024
# The stdlib JSON parser holds the GIL, so a thread would still pause the event loop.
# Keep this inline check well below archive_max_body_bytes. Larger answers go unlinked.
SERVED_CHECK_MAX = 256 * 1024


class _ChildTooLarge(Exception):
    """A child's answer passed `ROUTED_BODY_MAX`: no answer from this child, nothing billed."""


async def _read(response: UpstreamResponse) -> bytes:
    chunks, size = [], 0
    try:
        async for chunk in response.body_stream:
            size += len(chunk)
            if size > ROUTED_BODY_MAX:
                raise _ChildTooLarge(f"answer is over treg's {ROUTED_BODY_MAX >> 20} MiB routed read")
            chunks.append(chunk)
    finally:
        await response.close()
    return b"".join(chunks)


def _finished_on_submission(descriptor: dict, raw: bytes) -> bool:
    """The child already answered (`terminal_on_submission`): judged like any synchronous answer."""
    try:
        return asynctasks_rules.finished_on_submission(descriptor, json.loads(raw))
    except (ValueError, UnicodeDecodeError):
        return False


async def _remember_pending_task(parent: CallContext, endpoint_id: str, descriptor: dict,
                                 task_id: str, kickoff: bytes) -> None:
    """Name the child's task under the parent's call id: the id a routed caller holds."""
    try:
        poll_url = asynctasks_rules.extract_submission(descriptor, json.loads(kickoff)).poll_url
    except ValueError:
        poll_url = None
    try:
        await async_task_app.remember_routed_task(
            parent.call_ref, parent.input.caller.org_id, endpoint_id, descriptor,
            task_id, poll_url, parent.meta.tags)
    except Exception:
        log.warning("could not record the pending task of routed call %s", parent.call_ref,
                    exc_info=True)


async def _async_cost(parent: CallContext, child_ref: str) -> int | None:
    """Read the original async task's terminal money truth; None when it has not settled (BYOK has
    no task row)."""
    org_id = parent.input.caller.org_id
    if org_id is None:
        return None
    views = await async_task_app.views_for(
        org_id, [child_ref], pinned_tags=getattr(parent.meta, "tags", None), answers=False)
    settled = (views.get(child_ref) or {}).get("settled_micro")
    return int(settled) if settled is not None else None


def _note_cost_evidence(child: CallContext, status: int, charged: int, *, settled: bool = True) -> None:
    """Whether this answered attempt leaves its routed root's charge as evidence of what the job
    costs (`CallRecord.route_cost_hit`): not when it was answered free from the archive, or is
    still running or unsettled. The team's own key is judged over every attempt (`_attempt`)."""
    if (child.cached and not charged) or status == 202 or not settled:
        (child.routed_root or child).route_cost_unfit = True


def _attempt(child: CallContext, tier: str | None = None) -> CallContext:
    """Register an attempt on its routed root, whatever becomes of it."""
    (child.routed_root or child).route_attempts.append((child, tier))
    return child


def _sent_on_own_key(root: CallContext) -> bool:
    """Whether any attempt under this root sent a request on the team's own key, failed or not.
    A local refusal sent nothing and does not count."""
    return any((child.reached_provider or child.dispatched)
               and (tier or child.credential_tier) in ("tool", "credential")
               for child, tier in root.route_attempts)


_WAITABLE_429 = ("burst", "quota", "unknown")


def _upstream_rate_limit(provider: str, response: UpstreamResponse, raw: bytes) -> tuple[bool, int | None]:
    """Is this provider 429 a rate limit the caller can wait out, and the seconds it named (its
    Retry-After, or the time left to a reset it gave), None when it named none. A 429 the capacity
    table reads as an empty balance, or that only quotes an out-of-credit phrase, is not one."""
    now = datetime.now(UTC).replace(tzinfo=None)
    signal = classify_capacity(provider, response.status, response.raw_headers, body=raw, now=now)
    if signal is None or signal.kind not in _WAITABLE_429 or (signal.kind == "unknown" and signal.signature):
        # A provider's own `unknown` signature names something waiting does not fix (Hirebase's
        # "only M of your plan's included N remain": a smaller request fits now, the same never).
        return False, None
    if signal.retry_after_s is not None:
        return True, signal.retry_after_s
    if signal.resets_at is not None:
        return True, max(0, math.ceil((signal.resets_at - now).total_seconds()))
    return signal.kind != "quota", None


def _unsent(not_sent: set[int], child: CallContext, attempt: Attempt) -> None:
    """Record a skipped candidate as never sent, unless its child already reached the provider (a
    direct attempt before an overflow refused for its price, say)."""
    if not (child.reached_provider or child.dispatched):
        not_sent.add(id(attempt))


def _header(response: UpstreamResponse, name: str) -> str | None:
    wanted = name.lower().encode("latin-1")
    for k, v in response.raw_headers:
        if k.lower() == wanted:
            return v.decode("latin-1")
    return None


async def run_routed(parent: CallContext, ep: dict, body_bytes: bytes, get_header, upstream_client: httpx.AsyncClient,
                     execute_child, *, elapsed_ms: Callable[[], int] | None = None, audit_client: str = "",
                     keyed: bool = False) -> tuple[UpstreamResponse, int]:
    """Execute a routed call under `parent`. Returns (the assembled response, total charged).

    A child that charges nothing releases its hold at once, before the next child reserves. Every
    child that bills leaves its hold OPEN in `pending` (CallContext.deferred_settles) and this call
    closes all of them once, at the end: settled when the routed call answers (a hit, or a 200
    miss), released when it fails. A routed check hands its own children's holds up to the find
    (`parent.deferred_settles`), so a find cancelled or failed after the check charges neither. A routed call that fails charges the caller nothing, even when
    a provider on the way answered and billed treg (owner decision 2026-09-21).

    A child may take from the team's allowance instead of holding (`_allow_children`); its take is
    closed with the holds, the same way. Every charge keeps the keyed root's mark, a nested routed
    call's too; only the root releases its own hold on the mark."""
    if detail := catalog_exclusion(parent.input.caller, ep):
        raise AuthorizationFailed("tool_access_denied", status_code=403, detail=detail)
    if parent.routed_root is None and parent.input.options.routed_async_wait_budget_s is not None:
        elapsed = max(0, elapsed_ms()) if elapsed_ms is not None else 0
        parent.routed_async_wait_started = time.monotonic() - elapsed / 1000.0
    tried: list[Attempt] = []
    pending: list = []
    mark = await _allow_children(parent, keyed)
    charge_mark = (parent.routed_root or parent).allowance_mark
    removed = 0

    async def counted_child(child: CallContext, client: httpx.AsyncClient) -> UpstreamResponse:
        nonlocal removed
        answer = await execute_child(child, client)
        removed += suppression_answer.removed_of(answer.raw_headers)
        return answer

    try:
        response, spent = await _run_routed(parent, ep, body_bytes, get_header, upstream_client,
                                            counted_child, pending, tried=tried)
        if removed:
            response.raw_headers += ((suppression_answer.HEADER.lower().encode("latin-1"), str(removed).encode()),)
        # A 202 counts as a success, but its ticket says nothing about time to a completed answer.
        duration_ms = None if response.status == 202 or elapsed_ms is None else elapsed_ms()
        _summarize(parent, duration_ms=duration_ms)
        _audit_parent(parent, ep, response.status, spent, audit_client, duration_ms=duration_ms)
    except CallFailure as exc:
        if parent.route_variant_ran:
            # The plan was made, so the caller learns which order it ran even on a failure.
            exc.headers["X-Treg-Route-Variant"] = parent.route_variant_ran
        released = sum(int(a.get("charged_micro") or 0) for a in (exc.detail.get("tried") or [])
                       if isinstance(a, dict)) if isinstance(exc.detail, dict) else 0
        await _close(parent, pending, charge=False, why=f"routed_{exc.kind}", mark=charge_mark,
                     release=mark is not None)
        if isinstance(exc.detail, dict):
            exc.detail["charged_micro"] = 0
            if released:
                exc.detail["released_micro"] = released
            for a in exc.detail.get("tried") or []:
                if isinstance(a, dict):
                    a["charged_micro"] = 0
        raise
    except BaseException:
        await _close(parent, pending, charge=False, why="routed_aborted", mark=charge_mark,
                     release=mark is not None)
        raise
    finally:
        parent.routed_attempts = sum(t.outcome != "skipped" for t in tried)
    if parent.deferred_settles is not None:
        parent.deferred_settles.extend(pending)
        return response, spent
    await _close(parent, pending, charge=True, mark=charge_mark, release=mark is not None)
    return response, spent


async def _allow_children(parent: CallContext, keyed: bool) -> str | None:
    """Decide once, at the routed root, whether its routed children may take from the team's
    allowance; a nested routed call (a routed check or upgrade) inherits the answer. A keyed root
    is marked in flight first: a child's take leaves no hold, so the mark is what a stale claim
    reads until the children's charges are written. Returns the mark to release, if one was set."""
    if parent.routed_allowance is not None:
        return None
    org_id = parent.input.caller.org_id
    allowed = (":" not in parent.call_ref and parent.input.sponsored is None
               and allowance_runtime.routed_listed(org_id))
    mark = None
    if allowed and keyed:
        if await idempotency.mark_in_flight(parent.call_ref):
            mark = parent.allowance_mark = parent.call_ref
            allowance_runtime.hold_mark(mark)
        else:
            allowed = False
    parent.routed_allowance = allowed
    return mark


async def _close(parent: CallContext, pending: list, *, charge: bool, why: str = "",
                 mark: str | None, release: bool) -> None:
    """`close_deferred`, each charge keeping `mark`, and then the root's own hold on the mark
    (`release`), in a task a second cancellation cannot stop
    halfway: a child's take not finished stays out of every call's reach until its hold is
    closed. A cancellation that arrives meanwhile is raised once the close is done."""
    if charge and any(d.epoch is not None and d.billable for d in pending):
        (parent.routed_root or parent).allowance_charged = True

    jobs = [d for d in pending if isinstance(d, async_task_app.JobHold)]
    pending[:] = [d for d in pending if not isinstance(d, async_task_app.JobHold)]

    async def work() -> None:
        try:
            await close_deferred(pending, charge=charge, why=why, mark=mark)
            await async_task_app.close_jobs(jobs, charge=charge)
        finally:
            if release and mark is not None:
                try:
                    await allowance_runtime.release_mark(mark)
                except Exception:
                    log.warning("releasing the in-flight mark of %s failed", mark, exc_info=True)

    task = asyncio.ensure_future(work())
    cancelled = False
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            cancelled = True
    if cancelled:
        raise asyncio.CancelledError


def _second_host(e: dict) -> bool:
    """A row resolve calls on another of its provider's hosts: a `host` the provider approves."""
    prov = oauth_providers.get(e["provider"])
    return bool(e.get("host") and prov is not None and prov.catalog_targets)


def _no_candidate_refusal(ep: dict, plan, options: RouteOptions) -> CallFailure:
    """The refusal for a routed call whose plan kept no candidate, with who it is on."""
    if any(d.get("access") for d in plan.dropped):
        return AuthorizationFailed("tool_access_denied", status_code=403, detail={
            "error": "tool_access_denied", "endpoint_id": ep["id"], "dropped": plan.dropped, "charged_micro": 0,
            "message": f"No provider for {ep['id']!r} is available with your tool access. "
                       "Ask an admin to check the routed tool and the team's registered tools."})
    by_id, excluded = catalog_store.load().by_id, {p.lower() for p in options.exclude}
    capacity_drop = any(not d.get("strict")
                        and not str(d.get("why", "")).startswith(("needs ", "cannot scope by ", "cannot return "))
                        and str((by_id.get(d["endpoint_id"]) or {}).get("provider")).lower() not in excluded
                        for d in plan.dropped)
    strict_drop = [d for d in plan.dropped if d.get("strict")]
    scope_drop = [d for d in plan.dropped if str(d.get("why", "")).startswith("cannot scope by ")]
    if not capacity_drop and any(str(d.get("why", "")).startswith("cannot return ") for d in plan.dropped):
        return ResolutionFailed("route_no_candidate", status_code=422, detail={
            "error": "no_route_candidate", "endpoint_id": ep["id"], "identity_variant": list(plan.variant),
            "dropped": plan.dropped,
            "message": f"no provider {ep['id']} can ask here returns every field in required_fields "
                       f"({', '.join(options.required_fields)}); name fewer. Nothing was charged."})
    if options.free_only:
        return ResolutionFailed("route_no_candidate", status_code=503 if capacity_drop else 422, detail={
            "error": "no_route_candidate", "endpoint_id": ep["id"], "identity_variant": list(plan.variant),
            "dropped": plan.dropped,
            "message": (f"none of {ep['id']}'s tools priced at $0 can serve this request"
                        f"{' right now' if capacity_drop else ''}, and :free asks no other. Call it without :free "
                        "to ask the paid ones too. Nothing was charged.")})
    return ResolutionFailed("route_no_candidate", status_code=503 if capacity_drop else 422, detail={
        "error": "no_route_candidate", "endpoint_id": ep["id"], "identity_variant": list(plan.variant),
        "dropped": plan.dropped,
        "message": (f"no provider can serve {ep['id']} for this identity right now" if capacity_drop else
                    f"no provider for {ep['id']} can send every key you sent together"
                    + (f" among those {EXCLUDE_HEADER} leaves; check that list, or send fewer keys"
                       if options.exclude else "; send fewer keys")
                    if scope_drop and not strict_drop else
                    f"no provider can serve {ep['id']} for this identity right now" if not strict_drop else
                    f"no provider for {ep['id']} can honour every filter you sent for this identity "
                    f"(X-Treg-Route-Strict-Filters): " + "; ".join(f"{d['endpoint_id']} {d['why']}" for d in strict_drop)
                    + ". Send an identity a filter-aware provider accepts, or drop the header to accept a looser answer")})


def _variant_header(plan) -> dict[str, str]:
    """`X-Treg-Route-Variant`: the variant whose rule ordered the call, or the base rules' name
    (`call_variant.BASE_ROUTE`) when no variant ran (a free call), none of its rules matched, or
    `X-Treg-Route-Prefer` replaced it."""
    rule = plan.route_rule or {}
    asked = rule.get("route_variant")
    ran = asked if asked and not rule.get("route_variant_fallback") else call_variant.BASE_ROUTE
    return {"X-Treg-Route-Variant": ran}


RuleDecision = tuple  # (route_rules Decision | None, fell back to the default rules, segment meta)


def _default_route(options: RouteOptions, *, sponsored: bool, child: bool = False) -> None:
    """A paid call that names no route variant runs `call_variant.DEFAULT_ROUTE`. A free call (`:free`
    on the sponsored service, `X-Treg-Route: free`) keeps the base rules: its rules' check could not
    run there (`route_sponsored_unsupported`), and nobody pays for more providers. So does a routed
    call's own follow-up (`child`: `X-Treg-Route-Upgrade`, a check, a name lookup): the call it
    serves decides what is checked, and a rule's check here would bill the same value twice. A
    default that is the base rules sets nothing, as before there was one."""
    if (options.route is None and not options.free_only and not sponsored and not child
            and call_variant.DEFAULT_ROUTE != call_variant.BASE_ROUTE):
        options.route, options.route_default = call_variant.DEFAULT_ROUTE, True


def resolve_rules(contract, identity_given: dict, options: RouteOptions) -> RuleDecision:
    """The published rule set's say on this call, read once: the asked variant's rule for its
    segment, else (`fallback`) the default rules' rule. `(None, False, {})` with rules off."""
    if not route_rules_app.enabled():
        return None, False, {}
    input_type, meta, _ = call_events.segment(contract, identity_given)
    segment = {**meta, "input_type": input_type}
    decision = route_rules_app.decide(contract.capability, segment, options.route)
    if options.route and decision is not None and decision.rule is None:
        # No rule of the asked variant for this segment: the default rules order it.
        return route_rules_app.decide(contract.capability, segment), True, meta
    return decision, False, meta


def _variant_verify(decision: RuleDecision, options: RouteOptions) -> None:
    """The check the route variant's rule for this call asks for, as `X-Treg-Route-Verify` would set
    it. Only a variant's own rule adds one, never the default rules it fell back to. A call that
    named no variant and chose its providers (`X-Treg-Route-Prefer`) runs no variant order, so it
    gets no check either: it would bill one the caller never asked for.

    A caller's own header wins, with one exception: `true` asks for the check and names no bar, so it
    keeps the bar of a rule that runs that same check as `strict`. The caller's `strict` is a bar of
    its own (only a `reject` word is a miss), `name` is another check, and `false` runs none."""
    if options.route_default and options.prefer:
        return
    rule = decision[0].rule if decision[0] and not decision[1] else None
    verify = rule.verify if rule else None
    if options.verify_sent and not (verify == "strict" and options.verify and not options.verify_strict):
        return
    if verify:
        options.verify, options.verify_strict, options.verify_name = True, verify in ("strict", "name"), verify == "name"
        options.verify_accept = verify == "strict"


def _async_wait_remaining_s(root: CallContext) -> float | None:
    budget_s = root.input.options.routed_async_wait_budget_s
    if budget_s is None or root.routed_async_wait_started is None:
        return None
    return max(0.0, budget_s - (time.monotonic() - root.routed_async_wait_started))


def _async_budget_exhausted(root: CallContext) -> bool:
    remaining = _async_wait_remaining_s(root)
    return remaining is not None and remaining < async_bridge.MIN_POLL_INTERVAL_S


async def _run_routed(parent: CallContext, ep: dict, body_bytes: bytes, get_header, upstream_client: httpx.AsyncClient,
                      execute_child, pending: list, *, tried: list[Attempt]) -> tuple[UpstreamResponse, int]:
    try:
        given = json.loads(body_bytes or b"{}")
    except ValueError as exc:
        raise ResolutionFailed("catalog_parameter_invalid", status_code=400, parameter="body", rule="json",
                               detail=f"{ep['id']} expects a JSON object body") from exc
    if not isinstance(given, dict):
        raise ResolutionFailed("catalog_parameter_invalid", status_code=400, parameter="body", rule="type",
                               detail=f"{ep['id']} expects a JSON object body")
    contract = catalog_store.load().contracts.get(ep["capability"])
    # Before the cursor is read: a cursor is bound to the question, which this option is no part of.
    required_fields = _read_required_fields(ep, contract, given)
    # `cursor` resumes a paged answer on the endpoint that served it; it is no part of the question.
    paged = "cursor" in given
    cursor = given.pop("cursor") if paged else None
    resume = _read_cursor(ep, cursor, given) if paged else None
    # The call event still counts a continuation as a later page (`call_events.page_position`).
    parent.route_summary = {"identity": given, "size": len(body_bytes or b""),
                            **({"cursor": cursor} if paged else {})}
    declared = set(contract.identity_specs) | set(contract.filters or {}) if contract else set()
    if paging := sorted(k for k in given if k in _PAGING_KEYS and k not in declared):
        # Dropped silently, the next "page" is page one again and bills again.
        raise ResolutionFailed("catalog_parameter_invalid", status_code=422, rule="unsupported", detail={
            "error": "route_paging_unsupported", "endpoint_id": ep["id"], "fields": paging,
            "message": f"{ep['id']} cannot send {', '.join(paging)}; a repeat would return the same rows and bill "
                       "again. To page, send the previous answer's output.next_cursor as `cursor` with the same body "
                       "(null means no next page there). Nothing was charged."})
    options = RouteOptions.from_headers(
        get_header, int(round(contract.default_max_cost_usd * 1_000_000)) if contract and contract.default_max_cost_usd else None)
    options.required_fields = required_fields
    if required_fields and options.upgrade:
        # An upgrade joins two providers' answers, which would fill a required field from another one.
        raise ResolutionFailed("catalog_parameter_invalid", status_code=422, rule="unsupported", detail={
            "error": "route_required_fields_unsupported", "endpoint_id": ep["id"],
            "message": f"required_fields does not work with {UPGRADE_HEADER}; drop one. Nothing was charged."})
    if resume:
        # A page continues one provider's list: no other provider, no merge, no fill to a limit.
        options.waterfall, options.merge, options.min_results = False, False, None
    elif (contract and options.waterfall and not get_header(MIN_RESULTS_HEADER) and not get_header(MERGE_HEADER)
            and (target := contract.fill_target(given))):
        # `fill_limit_when`: the caller's `limit` is how many rows it wants, so a shorter answer
        # goes on to the next provider and the rows add up, within MAX_WEAK_FALLBACKS and the cost cap.
        options.min_results, options.merge = target, True
    _default_route(options, sponsored=parent.input.sponsored is not None, child=parent.input.routed_child)
    rule_decision = resolve_rules(contract, given, options) if contract else None
    if options.route and rule_decision and options.waterfall:
        _variant_verify(rule_decision, options)
    sponsored = parent.input.sponsored
    if sponsored is not None:
        if options.verify or options.upgrade:
            raise ResolutionFailed("catalog_parameter_invalid", status_code=422, rule="unsupported", detail={
                "error": "route_sponsored_unsupported", "endpoint_id": ep["id"],
                "message": f"{VERIFY_HEADER} and {UPGRADE_HEADER} do not work with :free; drop them, or call "
                           f"{ep['id']} without :free. Nothing was counted."})
        options.max_cost_micro = None
    if options.verify_name and (contract is None or contract.check_name is None or not options.waterfall):
        # Refused before anything is planned or held, like strict below.
        owned = sorted(f"treg.{cap}" for cap, c in catalog_store.load().contracts.items() if c.check_name)
        raise ResolutionFailed("catalog_parameter_invalid", status_code=422, rule="unsupported", detail={
            "error": "route_verify_unsupported", "endpoint_id": ep["id"],
            "message": (f"{VERIFY_HEADER}: name needs the waterfall; drop {WATERFALL_HEADER}: 0. "
                        if contract and contract.check_name else
                        f"{VERIFY_HEADER}: name works only on {', '.join(owned)}. ")
                       + "Nothing was charged."})
    check = (contract.check_name if options.verify_name else contract.check) if contract else None
    if options.verify and check is None:
        # Refused before anything is planned or held: an agent must not believe a check ran.
        checked = sorted(f"treg.{cap}" for cap, c in catalog_store.load().contracts.items() if c.check)
        raise ResolutionFailed("catalog_parameter_invalid", status_code=422, rule="unsupported", detail={
            "error": "route_verify_unsupported", "endpoint_id": ep["id"],
            "message": f"{VERIFY_HEADER} works only on {', '.join(checked)}; {ep['id']} has no check. "
                       "Nothing was charged."})
    if options.verify_strict and not (check.reject and options.waterfall):
        # Refused before anything is planned or held, like confirm: an agent must not believe a
        # rejected hit was looked past.
        strict = sorted(f"treg.{cap}" for cap, c in catalog_store.load().contracts.items() if c.check and c.check.reject)
        raise ResolutionFailed("catalog_parameter_invalid", status_code=422, rule="unsupported", detail={
            "error": "route_verify_unsupported", "endpoint_id": ep["id"],
            "message": (f"{VERIFY_HEADER}: strict needs the waterfall; drop {WATERFALL_HEADER}: 0. " if check.reject else
                        f"{VERIFY_HEADER}: strict works only on {', '.join(strict)}. ")
                       + "Nothing was charged."})
    if options.confirm and (contract is None or not contract.confirm or not options.waterfall):
        # Refused before anything is planned or held, like the check: an agent must not believe a
        # second provider was asked. With the waterfall off there is no second provider to ask.
        confirmable = sorted(f"treg.{cap}" for cap, c in catalog_store.load().contracts.items() if c.confirm)
        raise ResolutionFailed("catalog_parameter_invalid", status_code=422, rule="unsupported", detail={
            "error": "route_confirm_unsupported", "endpoint_id": ep["id"],
            "message": (f"{CONFIRM_HEADER} needs the waterfall; drop {WATERFALL_HEADER}: 0. " if contract and contract.confirm else
                        f"{CONFIRM_HEADER} works only on {', '.join(confirmable)}; {ep['id']} has no confirm field. ")
                       + "Nothing was charged."})
    if options.decisive and (contract is None or not contract.verdict_decisive or not options.waterfall):
        # Refused before anything is planned or held, like confirm: with no deciding words, or no
        # waterfall to go on with, the caller would believe an undecided answer was the last word.
        decidable = sorted(f"treg.{cap}" for cap, c in catalog_store.load().contracts.items() if c.verdict_decisive)
        raise ResolutionFailed("catalog_parameter_invalid", status_code=422, rule="unsupported", detail={
            "error": "route_decisive_unsupported", "endpoint_id": ep["id"],
            "message": (f"{DECISIVE_HEADER} needs the waterfall; drop {WATERFALL_HEADER}: 0. " if contract and contract.verdict_decisive else
                        f"{DECISIVE_HEADER} works only on {', '.join(decidable)}; {ep['id']} has no deciding verdict words. ")
                       + "Nothing was charged."})
    if options.domain_strict and (contract is None or not contract.advice_domain_mismatch or not options.waterfall):
        # Refused before anything is planned or held, like confirm: an agent must not believe an
        # off-domain hit was looked past.
        matchable = sorted(f"treg.{cap}" for cap, c in catalog_store.load().contracts.items() if c.advice_domain_mismatch)
        raise ResolutionFailed("catalog_parameter_invalid", status_code=422, rule="unsupported", detail={
            "error": "route_domain_match_unsupported", "endpoint_id": ep["id"],
            "message": (f"{DOMAIN_MATCH_HEADER} needs the waterfall; drop {WATERFALL_HEADER}: 0. "
                        if contract and contract.advice_domain_mismatch else
                        f"{DOMAIN_MATCH_HEADER} works only on {', '.join(matchable)}. ")
                       + "Nothing was charged."})
    if options.ad_hashes and (contract is None or not contract.ad_hashes):
        # Refused before anything is planned or held: an agent must not believe hashes will come back.
        hashable = sorted(f"treg.{cap}" for cap, c in catalog_store.load().contracts.items() if c.ad_hashes)
        raise ResolutionFailed("catalog_parameter_invalid", status_code=422, rule="unsupported", detail={
            "error": "route_ad_hashes_unsupported", "endpoint_id": ep["id"],
            "message": f"{AD_HASHES_HEADER} works only on {', '.join(hashable)}. Nothing was charged."})
    if options.upgrade and (contract is None or (options.upgrade,) not in contract.identity
                            or options.upgrade not in contract.output):
        # Refused before anything is planned or held: the caller would believe a second lookup ran.
        raise ResolutionFailed("catalog_parameter_invalid", status_code=422, rule="unsupported", detail={
            "error": "route_upgrade_unsupported", "endpoint_id": ep["id"],
            "message": f"{UPGRADE_HEADER} names an identity key the answer carries and {ep['id']} accepts on its own; "
                       f"{options.upgrade!r} is not one. Nothing was charged."})
    if contract and (invalid := invalid_identity(contract, given)):
        raise ResolutionFailed("route_no_candidate", status_code=422, detail={
            "error": "invalid_identity", "endpoint_id": ep["id"], "invalid": invalid,
            "message": "; ".join(f"{i['field']} must be a {i['type']}" for i in invalid)
                       + ". Omit a field you don't have rather than sending a placeholder. Nothing was charged."})
    if contract:
        _require_list_sizes(ep, contract.identity_specs, given)
        _require_ranges(ep, contract.filters, given)
    for name, spec in ({**contract.identity_specs, **contract.filters}.items() if contract else ()):
        if name in given and (found := params.check(spec, given[name], enum_examples=True)):
            if param_check_refuses():
                raise _parameter_refused(ep, f"body.{name}", *found)
            would_refuse(ep["id"], f"body.{name}", found[0], "routed", "routed", call_ref=parent.call_ref)
            break
    await capacity_view.load()
    if get_settings().overflow_mode != "off":
        await overflow_routes_view.load()
    if parent.team is not None:
        await parent.team.recheck()   # the request body was read since
    plan = await build_plan(ep, given, parent.input.caller, options, probe=True, credentials=parent.team,
                            sponsored=(sponsored_call.routed_children(ep, sponsored.pins, source=sponsored.source)
                                       if sponsored else None),
                            rule_decision=rule_decision, route=parent.input.route or ep["id"],
                            end_user=parent.input.options.end_user is not None)
    for drop in plan.would_drop:
        would_refuse(drop["endpoint_id"], drop["parameter"], drop["rule"], drop["tier"], "routed_plan",
                     call_ref=parent.call_ref)
    if resume:
        plan.candidates = [c for c in plan.candidates if c.endpoint["id"] == resume[0]]
        if not plan.candidates:
            if any(d.get("access") and d["endpoint_id"] == resume[0] for d in plan.dropped):
                raise _no_candidate_refusal(ep, plan, options)
            raise ResolutionFailed("route_no_candidate", status_code=503, detail={
                "error": "route_page_unavailable", "endpoint_id": ep["id"], "page_endpoint": resume[0],
                "message": f"{resume[0]}, which served the earlier pages, cannot serve this one right now. Retry "
                           "later, or start again without `cursor`. Nothing was charged."})
    if required_fields:
        plan.route_rule = {**(plan.route_rule or {}), "route_required_fields": ",".join(required_fields)}
    _summarize(parent, route_rule=plan.route_rule, **({"health": plan.health} if plan.health else {}))
    parent.route_variant_ran = _variant_header(plan)["X-Treg-Route-Variant"]
    if not plan.candidates:
        raise _no_candidate_refusal(ep, plan, options)
    # On a search, rank() puts specificity ahead of price, so candidates[0] can cost more than a
    # later one. Refuse only when none of them fit the ceiling, and name the true minimum.
    if options.max_cost_micro is not None and all(
            (cand.price_micro or 0) > options.max_cost_micro for cand in plan.candidates):
        cheapest = min(plan.candidates, key=lambda cand: cand.price_micro or 0)
        _summarize(parent, max_cost_micro=options.max_cost_micro, cost_skipped=tuple(_endpoints(plan.candidates)))
        raise ResolutionFailed("route_max_cost", status_code=402, detail={
            "error": "route_max_cost", "endpoint_id": ep["id"], "max_cost_micro": options.max_cost_micro,
            "cheapest_micro": cheapest.price_micro, "plan": plan.view()["plan"],
            "message": f"the cheapest candidate ({cheapest.endpoint['id']}) costs more than {MAX_COST_HEADER}"})
    spent = 0
    checks_held = 0    # still-running checks' holds: not charged yet, but no longer this call's to spend
    errors = 0
    rejections = 0  # vendor 4xx answers among them
    too_large = 0  # attempts cut by treg's own routed-read cap, not a provider failing
    rejected_by: set[str] = set()  # providers that answered a vendor 4xx
    winner: tuple[Candidate, dict, dict, bytes] | None = None
    answers: list[tuple] = []      # every attempt that returned rows, for X-Treg-Route-Merge
    weak_hits = 0
    wall_seen = False   # a question_miss or strict-emptied answer was kept: every later answer counts toward the bound
    best: tuple[int, tuple[Candidate, dict, dict, bytes]] | None = None   # best WEAK answer seen
    other_subject: list[tuple[_OtherSubject, tuple]] = []   # X-Treg-Route-Complete: answers about another subject, never returned unconfirmed
    cost_capped = False            # true when any candidate was skipped due to max-cost ceiling
    rate_waits: list[int] = []     # retry_after_s of candidates skipped by treg's own rate window
    capacity_waits: list[int] = []  # seconds before asking again a provider whose treg account is out
    quota_refusals: list[CallFailure] = []  # the team's own endpoint allowance, used up
    rate_limited: dict[int, int | None] = {}  # id(attempt) -> wait, for a provider's own waitable 429
    not_sent: set[int] = set()     # id(attempt) of candidates skipped before their request left
    admission_refusals: list[admission.AdmissionDenied] = []  # treg money the team may not use
    request_refusals: list[CallFailure] = []  # a parent header or a URL one provider cannot be sent
    team_busy: list[CallFailure] = []  # treg's own transient team-level refusals (_TEAM_BUSY)
    sponsor_refusals: list[CallFailure] = []
    counted = sponsored is not None and any(not catalog_store.zero_price(c.endpoint) for c in plan.candidates)
    calls_left: bool | None = None
    over_cap: tuple[Candidate, CallFailure] | None = None  # the first child dearer than a free call covers
    unconfirmed: list[tuple[str, tuple]] = []   # X-Treg-Route-Confirm: hits waiting for a second provider
    off_domain: list[tuple] = []   # X-Treg-Route-Domain-Match: strict: hits at another mail domain, the first kept as the fallback
    other_name: list[tuple] = []   # companies.enrich by name: hits naming another company, the first kept as the fallback
    # X-Treg-Route-Verify: name: who was asked about; the check looks `full_name` up once when it was not sent.
    # The identity's own `full_name` may be derived from a first or last name alone.
    person = {**plan.identity, "full_name": _full_name(given)}
    checks: dict[str, dict] = {}   # X-Treg-Route-Verify: strict: value found -> its check, each value checked once
    failed_checks: list[dict] = []   # X-Treg-Route-Verify: strict: the check of every hit it rejected, in order
    strict_emptied: list[tuple] = []   # answers whose every row broke a sent filter
    strict_notes: dict[int, dict] = {}  # id(candidate) -> what the row filters removed from its answer
    errored: list[tuple[Attempt, str]] = []     # answered-but-failed attempts and their child call ids
    answered_by: dict[int, str] = {}   # id(candidate) -> the child call ref whose answer it holds
    confirmed_by: str | None = None
    # X-Treg-Route-Decisive: answers whose verdict did not decide, the word that came back, and the
    # measured quality the providers left are ordered by once the first attempt has not decided.
    undecided: list[tuple] = []
    undecided_words: list[str] = []
    decided_by: str | None = None
    quality = await _route_quality(ep["capability"]) if options.decisive or options.quality else None
    ordered_on: str | None = None
    queue = list(enumerate(plan.candidates))
    # A published rule's `max_hops`: providers this walk actually asked (`_asked`), each counted
    # once however many of its endpoints, retries or polls ran.
    asked: list[tuple[str, CallContext]] = []
    cap_skipped = False   # a candidate was left unasked because of max_hops
    walked_out = False    # the walk ran out of candidates rather than stopping on an answer or a bound

    def hops() -> set[str]:
        return {provider for provider, c in asked if _asked(c)}

    def within_cap(provider: str) -> bool:
        if plan.max_hops is None:
            return True
        done = hops()
        return provider in done or len(done) < plan.max_hops

    walk_started = time.monotonic()

    def out_of_errors() -> bool:
        """No failure is left to fall back from. The last fallback is only for a walk that failed
        fast, so a walk of slow failures takes no longer for having it, and never follows as many
        rejections: those are the request's own fault."""
        return (not plan.contract.idempotent or errors > MAX_ERROR_FALLBACKS or rejections >= MAX_ERROR_FALLBACKS
                or (errors == MAX_ERROR_FALLBACKS and time.monotonic() - walk_started >= ERROR_WALK_S))

    def retry_page(n: int, cand: Candidate, child: CallContext, failed_status: int | None = None) -> None:
        """Ask a continued page's provider once more: its cursor means nothing to another. Not after
        a 4xx, other than the `failed_status` that is its own failure, and one that is failing right
        now is asked only the once its health probe allows."""
        failing = route_health.mode() == "on" and plan.health.get(
            cand.endpoint["id"], health_rules.OK) not in (health_rules.OK, health_rules.SLOW)
        if resume and n == 0 and not failing and not child.refusals - {failed_status}:
            queue.append((1, cand))

    def cost_skip(cand: Candidate) -> None:
        nonlocal cost_capped
        cost_capped = True
        skipped = (parent.route_summary or {}).get("cost_skipped", ())
        _summarize(parent, max_cost_micro=options.max_cost_micro, cost_skipped=(*skipped, cand.endpoint["id"]))

    def asked_enough() -> bool:
        """`required_fields`: whether two more providers were asked since the first answer that did
        not end the route, whatever each answered: every answer may bill. A skipped provider (over
        the ceiling, or treg's own account there is out) gave none and billed nothing."""
        first = next((i for i, t in enumerate(tried) if t.outcome == "weak"), None)
        return (bool(options.required_fields) and first is not None
                and sum(t.outcome != "skipped" for t in tried[first + 1:]) >= MAX_WEAK_FALLBACKS)

    def thin_why(core: dict) -> str | None:
        """Why an answer is too thin to end the route, else None."""
        if missing := _missing(options.required_fields, core):
            return f"no {', '.join(missing)}"
        return _thin(plan.contract, core) if options.complete else None

    def fullness(core: dict) -> int:
        """Orders thin answers: the required fields each carries first, then all it carries."""
        required = len(options.required_fields) - len(_missing(options.required_fields, core))
        return required * (len(plan.contract.output) + 1) + _filled(plan.contract, core)

    def kept() -> tuple | None:
        """The answer already paid for that the call returns when nothing better turns up. Every
        list that keeps one is read here, and only here."""
        if unconfirmed:
            return unconfirmed[0][1]
        if undecided:
            return undecided[0]
        if best is not None:
            return best[1]
        return next((held[0] for held in (off_domain, other_name, strict_emptied) if held), None)

    def marks(output: dict, outcome: str) -> dict:
        """What `_treg` says about whether an answer is about what was asked, confirmed and decided."""
        missing = {"missing_fields": _missing(options.required_fields, output)} if options.required_fields else {}
        if outcome not in ("hit", "weak"):
            return missing
        # Disclose whether the hit's mailbox domain matches the domain the caller sent. Never alter
        # the answer: a LinkedIn-only child that returns a former employer is still a billed hit
        # (under `X-Treg-Route-Domain-Match: strict`, returned only when nothing on-domain turned up).
        domain_match = _email_domain_match(plan.identity, output)
        # companies.enrich asked by name alone: say whether the returned company is the one named.
        name_match = _company_name_match(plan.contract, given, plan.identity, output)
        return {**({"domain_match": domain_match} if domain_match is not None else {}),
                **({"name_match": name_match} if name_match is not None else {}),
                **missing,
                **({"confirmation": {"field": plan.contract.confirm, "confirmed": confirmed_by is not None,
                                     "confirmed_by": confirmed_by}} if options.confirm else {}),
                **({"decision": {"decided": decided_by is not None, "decided_by": decided_by,
                                 "ordered_by": "quality" if ordered_on and quality else "price"}}
                   if options.decisive else {})}

    def note_missing(marked: dict) -> None:
        if marked.get("missing_fields"):
            _summarize(parent, route_rule={**((parent.route_summary or {}).get("route_rule") or {}),
                                           "route_missing_fields": ",".join(marked["missing_fields"])})

    # X-Treg-Route-Quality: the whole plan in order of measured answer quality for this identity,
    # the unrated behind in price order. A caller's own X-Treg-Route-Prefer order stands.
    if options.quality and not options.prefer and quality:
        try:
            queue = _by_quality(queue, quality, route_quality.variant_slice(plan.variant))
            ordered_on = route_quality.variant_slice(plan.variant)
        except Exception:  # a bad number keeps the price order
            log.warning("route quality ordering failed", exc_info=True)
    root = parent.routed_root or parent
    while queue:
        if options.verify_strict and len(checks) > MAX_WEAK_FALLBACKS:
            break   # the last check this call may make did not end it: what passed so far is the answer
        # A caller's own X-Treg-Route-Prefer order stands; quality orders only the router's own choice.
        if options.decisive and not options.prefer and any(t.outcome != "skipped" for t in tried):
            on = "catch_all" if "catch_all" in undecided_words else "all"
            if on != ordered_on:
                try:
                    queue = _by_quality(queue, quality, on)
                except Exception:  # quality only orders the fallback; a bad number keeps the order it had
                    log.warning("route quality ordering failed", exc_info=True)
                    quality = None
                ordered_on = on
        if asked_enough():
            break
        n, cand = queue.pop(0)
        if not within_cap(cand.endpoint["provider"]):
            cap_skipped = True
            continue
        if options.max_cost_micro is not None and spent + checks_held + (cand.price_micro or 0) > options.max_cost_micro:
            tried.append(Attempt(cand.endpoint["id"], cand.endpoint["provider"], "skipped", None, 0, "would exceed max cost"))
            not_sent.add(id(tried[-1]))
            cost_skip(cand)
            continue
        if rejected_by and (cand.endpoint["provider"] in rejected_by or not _free_on_failure(cand)):
            tried.append(Attempt(cand.endpoint["id"], cand.endpoint["provider"], "skipped", None, 0,
                                 "provider already rejected the request" if cand.endpoint["provider"] in rejected_by
                                 else "not retried on a paid provider (> 1¢/call) after a vendor 4xx"))
            continue
        if counted and catalog_store.zero_price(cand.endpoint):
            if calls_left is None:
                calls_left = await sponsored_call.has_calls_left(ep, parent.input.caller, sponsored)
            if not calls_left:
                tried.append(Attempt(cand.endpoint["id"], cand.endpoint["provider"], "skipped", None, 0,
                                     "no daily free call left here"))
                not_sent.add(id(tried[-1]))
                continue
        try:
            query, body = cand.adapter.to_upstream(plan.identity, cand.variant)
            if resume:
                _resume_at(cand.adapter, query, body, resume[1])
        except Exception as exc:  # noqa: BLE001 — adapter threw; record error and try next candidate
            errors += 1
            tried.append(Attempt(cand.endpoint["id"], cand.endpoint["provider"], "error", None, 0,
                                 f"adapter.to_upstream failed: {exc}"[:120]))
            if out_of_errors():
                break
            continue
        descriptor = cand.endpoint.get("async")
        if descriptor and _async_budget_exhausted(root) and any(t.outcome != "skipped" for t in tried):
            root.routed_budget_exhausted = True
            root.routed_async_skipped_budget += 1
            tried.append(Attempt(cand.endpoint["id"], cand.endpoint["provider"], "skipped", None, 0,
                                 "async wait budget exhausted"))
            not_sent.add(id(tried[-1]))
            continue
        # A filter the caller sent that this adapter never mentions is silently NOT applied - say so
        # on the attempt. Computed at planning time, where it also ranks the candidate down.
        ignored = cand.ignored
        remaining = max(0, options.max_cost_micro - spent - checks_held) if options.max_cost_micro is not None else None
        child = CallContext(input=_child_input(parent, cand.endpoint, query, body, remaining), call_ref=f"{parent.call_ref}:r{n}",
                            meta=parent.meta, deferred_settles=None if sponsored else pending,
                            routed_allowance=parent.routed_allowance, routed_root=root,
                            quota_admissions=parent.quota_admissions,
                            quota_pending=parent.quota_pending)
        asked.append((cand.endpoint["provider"], _attempt(child, cand.tier)))
        bound_s, cancel_s = _child_bound_s(cand), _child_timeout_s(cand)
        loop = asyncio.get_running_loop()
        started = loop.time()
        deadline = started + cancel_s if cancel_s is not None else None
        try:
            response = await _bounded(deadline, execute_child(child, upstream_client))
            if child.credential_tier == "platform-overflow":
                # Served through an overflow aggregator: the direct attempt's row and the
                # overflow's row share this call ref, so the ref cannot name one answer. No link.
                answered_by.pop(id(cand), None)
            else:
                answered_by[id(cand)] = child.call_ref
            _note_call(parent, plan, cand, child, tried)
            if 200 <= response.status < 300:
                # The latest successful attempt (never its async polls, `:p<k>`): the endpoint a
                # review of this call is credited to (application.feedback.submit_review), so
                # invitations target the same one.
                _summarize(parent, credited=cand.endpoint["id"])
        except _ChildTimedOut:
            # The child's own cancellation path released its hold (or left it to the deferred
            # close, which this marks unbillable): no answer, no charge. The next candidate runs.
            _note_call(parent, plan, cand, child, tried)
            _unbill(pending, child.call_ref)
            _note_health(cand, child, failed=True, slow=False)
            errors += 1
            tried.append(Attempt(cand.endpoint["id"], cand.endpoint["provider"], "error", 504, 0,
                                 f"no answer within {cancel_s:g} s; moved on"))
            if out_of_errors():
                break
            retry_page(n, cand, child)
            continue
        except CallFailure as exc:
            _note_call(parent, plan, cand, child, tried)
            if exc.kind == "route_max_cost":
                held = (exc.detail or {}).get("estimated_cost_micro") if isinstance(exc.detail, dict) else None
                tried.append(Attempt(cand.endpoint["id"], cand.endpoint["provider"], "skipped", None, 0,
                                     _over_ceiling(held, (options.max_cost_micro or 0) - spent - checks_held)))
                _unsent(not_sent, child, tried[-1])
                cost_capped = True
                if id(tried[-1]) in not_sent:
                    cost_skip(cand)
                continue
            if exc.kind == "org_endpoint_quota_exceeded":
                if isinstance(exc.detail, dict) and any(
                    endpoint == exc.detail.get("endpoint_id") for _, endpoint in parent.quota_pending
                ):
                    raise
                tried.append(Attempt(cand.endpoint["id"], cand.endpoint["provider"], "skipped",
                                     exc.status_code, 0, "endpoint call allowance exhausted"))
                _unsent(not_sent, child, tried[-1])
                quota_refusals.append(exc)
                continue
            if exc.kind == "provider_capacity":
                tried.append(Attempt(cand.endpoint["id"], cand.endpoint["provider"], "skipped",
                                     exc.status_code, 0, "treg's account is used up"))
                capacity_waits.append(exc.retry_after_s or CAPACITY_RETRY_AFTER_S)
                continue
            if exc.kind == "sponsored_over_cap":
                # The order is the route's own: a free call stops where it would need a dearer
                # provider rather than skip to a cheaper one further down.
                tried.append(Attempt(cand.endpoint["id"], cand.endpoint["provider"], "skipped",
                                     exc.status_code, 0, "costs more than a free call covers"))
                _unsent(not_sent, child, tried[-1])
                over_cap = (cand, exc)
                break
            if exc.kind in SPONSOR_REFUSALS:
                tried.append(Attempt(cand.endpoint["id"], cand.endpoint["provider"], "skipped",
                                     exc.status_code, 0, "sponsored call refused"))
                _unsent(not_sent, child, tried[-1])
                sponsor_refusals.append(exc)
                if exc.detail.get("limit_scope") == "team":
                    # Zero-price children still use the lazy balance check above.
                    queue = [item for item in queue if catalog_store.zero_price(item[1].endpoint)]
                    if not queue:
                        break
                continue
            if (header := _platform_header_refusal(exc)) is not None:
                # A header the parent carries that this provider refuses on treg's key (a key it
                # would read beside treg's): this provider only, not the job.
                tried.append(Attempt(cand.endpoint["id"], cand.endpoint["provider"], "skipped",
                                     exc.status_code, 0, f"treg's key does not take {header} here"))
                _unsent(not_sent, child, tried[-1])
                request_refusals.append(exc)
                continue
            if exc.kind == "invalid_url":
                # This provider takes the input in its URL and it is too long there; another may take
                # it in the body. Nothing was sent, so the provider is not judged.
                tried.append(Attempt(cand.endpoint["id"], cand.endpoint["provider"], "skipped",
                                     exc.status_code, 0, str(exc.detail)[:120]))
                _unsent(not_sent, child, tried[-1])
                request_refusals.append(exc)
                continue
            if exc.kind == "provider_rate_limited":
                tried.append(Attempt(cand.endpoint["id"], cand.endpoint["provider"], "skipped",
                                     exc.status_code, 0, "treg's account is at its rate limit"))
                _unsent(not_sent, child, tried[-1])
                rate_waits.append(exc.retry_after_s or 1)
                continue
            if exc.kind == "admission_denied":
                # Decided for this candidate's way of paying, not for the job: a later candidate on
                # the team's own key may still serve it, so this spends no error allowance.
                tried.append(Attempt(cand.endpoint["id"], cand.endpoint["provider"], "skipped",
                                     exc.status_code, 0, "treg's money is not available to this team here"))
                _unsent(not_sent, child, tried[-1])
                admission_refusals.append(exc)
                continue
            if exc.kind in _ENDS_ROUTE:
                raise  # an answer kept so far is not returned either, and nothing is charged
            if exc.kind in _GLOBAL_REFUSALS or exc.kind in _TEAM_BUSY:
                if kept() is not None or failed_checks:
                    # An answer (or a rejected hit) is already paid for: keep it, and say the next ask was refused.
                    tried.append(Attempt(cand.endpoint["id"], cand.endpoint["provider"], "skipped",
                                         exc.status_code, 0, f"refused by treg: {exc.kind}"))
                    break
                if exc.kind in _GLOBAL_REFUSALS:
                    raise  # the same refusal everywhere; nothing to fall back to
                # Transient and the team's own: the next candidate may find it clear, but nothing
                # here is a provider's failure, so it spends no error allowance.
                tried.append(Attempt(cand.endpoint["id"], cand.endpoint["provider"], "skipped",
                                     exc.status_code, 0, f"refused by treg: {exc.kind}"))
                _unsent(not_sent, child, tried[-1])
                team_busy.append(exc)
                if len(team_busy) >= MAX_TEAM_BUSY_TRIES:
                    break
                continue
            if (exc.status_code in _CALLER_FAULT and exc.kind not in _CANDIDATE_LOCAL_FAILURES
                    and not failed_checks and kept() is None):
                raise
            # The provider timed out or could not be reached. `upstream_busy` is treg's own
            # connection pool or in-flight cap: the request never left, so the provider is not judged.
            if isinstance(exc, GatewayFailed) and exc.kind != "upstream_busy":
                _note_health(cand, child, failed=True, slow=False)
            errors += 1
            tried.append(Attempt(cand.endpoint["id"], cand.endpoint["provider"], "error", exc.status_code, 0, str(exc.detail)[:120]))
            if out_of_errors():
                break
            if exc.kind in _UNANSWERED:
                retry_page(n, cand, child)
            continue
        try:
            raw = await _bounded(deadline, _read(response))
        except _ChildTimedOut:
            await _close_quietly(response)
            _unbill(pending, child.call_ref)
            _note_health(cand, child, failed=True, slow=False)
            errors += 1
            tried.append(Attempt(cand.endpoint["id"], cand.endpoint["provider"], "error", 504, 0,
                                 f"answer not finished within {cancel_s:g} s; moved on"))
            if out_of_errors():
                break
            retry_page(n, cand, child)
            continue
        except _ChildTooLarge as exc:
            # Too big to wrap, not the provider failing: unbilled, no health strike, and the next
            # candidate answers. The endpoint itself streams it when called directly.
            _unbill(pending, child.call_ref)
            errors += 1
            too_large += 1
            tried.append(Attempt(cand.endpoint["id"], cand.endpoint["provider"], "error", response.status, 0,
                                 f"{exc}; call {cand.endpoint['id']} directly, it streams"[:160]))
            if out_of_errors():
                break
            continue
        except Exception as exc:  # noqa: BLE001 — failed to read child's response body
            errors += 1
            tried.append(Attempt(cand.endpoint["id"], cand.endpoint["provider"], "error", response.status, 0,
                                 f"failed to read response: {exc}"[:120]))
            if out_of_errors():
                break
            if isinstance(exc, httpx.RequestError):
                retry_page(n, cand, child)
            continue
        failed, failed_team = _provider_failed(cand, child, response, raw)
        _note_health(cand, child, failed=failed, team=failed_team,
                     slow=bound_s is not None and loop.time() - started >= bound_s / 2)
        charged = int(_header(response, "X-Treg-Cost-Micro") or 0)
        if descriptor and parent.routed_root is None:
            root.routed_final_async_polls = 0
        async_outcome = ""
        if (descriptor and 200 <= response.status < 300
                and not _finished_on_submission(descriptor, raw)):
            kickoff_raw = raw
            reserved = charged
            poll_rule = descriptor.get("poll") or {}
            poll_ep = catalog_store.load().by_id.get(poll_rule.get("endpoint"))

            # The bridge awaits every poll in this iteration; the defaults pin this iteration's values.
            async def poll_task(task_id: str, poll_number: int, *, poll_ep=poll_ep, poll_rule=poll_rule,
                                remaining=remaining, child=child):
                root.routed_async_polls += 1
                if parent.routed_root is None:
                    root.routed_final_async_polls = poll_number
                if poll_ep is None:
                    raise RuntimeError(f"async poll endpoint {poll_rule.get('endpoint')!r} is not catalogued")
                query, document = asynctasks_rules.poll_inputs(poll_rule.get("param") or {"name": "id"}, task_id)
                poll_child = CallContext(
                    input=_child_input(parent, poll_ep, dict(query), document or {}, remaining),
                    call_ref=f"{child.call_ref}:p{poll_number}", meta=parent.meta,
                    # Enforce mode: the task's finished poll waits in `pending` for this call.
                    deferred_settles=pending if suppression_answer.enforce_mode() and not sponsored else None,
                    quota_admissions=parent.quota_admissions | {
                        (parent.input.caller.org_id, poll_ep["id"])})
                poll_response = await execute_child(poll_child, upstream_client)
                return poll_response, await _read(poll_response)

            wait_timeout_s = ROUTED_ASYNC_WAIT_SECONDS
            if (remaining_s := _async_wait_remaining_s(root)) is not None:
                wait_timeout_s = min(ROUTED_ASYNC_WAIT_SECONDS, remaining_s)
            waited = await async_bridge.await_terminal(
                descriptor, kickoff_raw, poll_task, timeout_s=wait_timeout_s)
            if wait_timeout_s < ROUTED_ASYNC_WAIT_SECONDS and waited.outcome == "pending":
                root.routed_budget_exhausted = True
            # Once submission produced a task id, only a declared terminal provider status can
            # permit waterfall fallback.  A bridge error with an id is still an uncertain live
            # task, so keep the hold/worker ownership and surface it as pending.
            if waited.outcome == "pending" or (
                    waited.outcome == "error" and waited.task_id):
                tried.append(Attempt(cand.endpoint["id"], cand.endpoint["provider"], "pending",
                                     202, 0, "provider is still processing", ignored=ignored))
                async_view = {
                    "task_id": waited.task_id,
                    "poll": descriptor.get("poll") or {},
                    "status": descriptor.get("status") or {},
                }
                body_out = {
                    "output": _empty_output(plan.contract),
                    "raw": json.loads(kickoff_raw),
                    "_treg": {
                        "served_by": cand.endpoint["id"], "provider": cand.endpoint["provider"],
                        "tier": cand.tier, "outcome": "pending", "tried": [t.view() for t in tried],
                        "call_ref": child.call_ref, "async": async_view,
                        "reserved_micro": reserved, "charged_micro": None,
                        **({"kept": _kept_view(held, tried, marks)} if (held := kept()) is not None else {}),
                        **({"dropped": plan.dropped} if plan.dropped else {}),
                    },
                }
                if ":" not in parent.call_ref:
                    await _remember_pending_task(parent, cand.endpoint["id"], descriptor,
                                                 waited.task_id, kickoff_raw)
                _summarize(parent, served_by=cand.endpoint["id"], tried_count=len(tried))
                _note_cost_evidence(child, 202, charged)
                # No link: the caller got the submission's ticket, and the answer filed later
                # under this ref is not what was delivered.
                return _json(body_out, 202, {
                    "X-Treg-Served-By": cand.endpoint["id"],
                    "X-Treg-Providers-Tried": ",".join(t.provider for t in tried),
                    "X-Treg-Route-Outcome": "pending",
                    "X-Treg-Reserved-Micro": str(reserved),
                    "X-Treg-Async": json.dumps(async_view, separators=(",", ":")),
                    "X-Treg-Child-Call-Id": child.call_ref,
                    **_variant_header(plan),
                }), spent
            if waited.response is not None:
                response = waited.response
            raw = waited.raw
            async_outcome = waited.outcome
            if waited.outcome == "error":
                _unbill(pending, child.call_ref)
                errors += 1
                tried.append(Attempt(cand.endpoint["id"], cand.endpoint["provider"], "error",
                                     response.status if response else None, 0, waited.detail[:120]))
                if out_of_errors():
                    break
                continue
            job = next((d for d in pending if isinstance(d, async_task_app.JobHold)
                        and d.call_id == child.call_ref and d.charge_micro is not None), None)
            settled = job.charge_micro if job is not None else await _async_cost(parent, child.call_ref)
            charged = settled if settled is not None else reserved if cand.tier == "platform" else 0
            _note_cost_evidence(child, response.status, charged, settled=settled is not None or cand.tier != "platform")
        else:
            _note_cost_evidence(child, response.status, charged)
        spent += charged
        if async_outcome == "failure":
            tried.append(Attempt(cand.endpoint["id"], cand.endpoint["provider"], "miss",
                                 response.status, charged, "asynchronous task failed", ignored=ignored))
            if options.waterfall:
                continue
            answered_by.pop(id(cand), None)   # the router writes this `raw`, not the provider
            winner = (cand, {}, {}, raw)
            break
        outcome = child_outcome(cand.endpoint, plan.contract, cand.adapter, response.status, raw,
                                tier=cand.tier, identity=plan.identity,
                                judge_tenant=child.credential_tier != "platform-overflow")
        if outcome.kind == "declared_miss":
            # The provider's declared "asked and answered: no result" status (`miss: {status, means}`
            # on the endpoint - aviato/hunter/leadmagic/... 404 a person they have no record of),
            # optionally narrowed by a body predicate (`when`) where one status carries both a miss
            # and a fault (prospeo 400 NO_MATCH vs INVALID_DATAPOINTS). It is a MISS, not a
            # rejected request, so a waterfall whose other providers all missed ends in a 200 miss,
            # not a 502 `route_failed`, and a caller can tell "nobody has it" from "treg broke".
            tried.append(Attempt(cand.endpoint["id"], cand.endpoint["provider"], "miss", response.status, charged, ignored=ignored))
            if options.waterfall:
                continue
            answered_by.pop(id(cand), None)   # the router writes this `raw`, not the provider
            winner = (cand, {}, {}, raw)
            break
        if outcome.kind == "not_found":
            # The provider reports that the TARGET does not exist (the scraped site answered 404 or
            # 410). Every other provider can only find the same nothing, or answer an empty page that
            # reads as a success, so the call ends here with that answer, charging nothing.
            tried.append(Attempt(cand.endpoint["id"], cand.endpoint["provider"], "not_found", response.status, charged))
            if (held := kept()) is not None and (spent > charged or held[0].tier in ("tool", "credential")):
                # An answer kept so far is paid for: the call ends with it, and the not-found
                # itself stays free, as it is when it ends the call alone.
                spent = _refund_errors([(tried[-1], child.call_ref)], pending, spent)
                break
            status = response.status if 400 <= response.status < 500 else 404
            raise ResolutionFailed("route_not_found", status_code=status, detail={
                "error": "route_not_found", "endpoint_id": ep["id"], "served_by": cand.endpoint["id"],
                "tried": [t.view() for t in tried], "charged_micro": spent,
                "message": f"{cand.endpoint['id']} reports that the target does not exist",
                "provider_response": raw[:600].decode("utf-8", "replace")})
        if outcome.kind == "rejected":
            # The vendor rejected the REQUEST. Usually the caller's mistake and the same answer
            # everywhere - but scrapers answer 400 for their own outages too, so the waterfall goes
            # on to providers that are FREE ON FAILURE (per_success / per_result / free / <= 1c per
            # call, another provider, the usual error bound). A dearer paid-per-call provider is
            # never asked to bill the same mistake twice.
            # Another provider already ANSWERED this same question (a hit, a weak hit or a miss), so
            # the question is valid and this rejection is this provider's own: note it and go on,
            # like any provider error, instead of ending the whole call as the caller's fault. The
            # rows already paid for are then still returned.
            if any(a.outcome in ("hit", "weak", "miss") for a in tried):
                tried.append(Attempt(cand.endpoint["id"], cand.endpoint["provider"], "rejected", response.status, charged,
                                     raw[:120].decode("utf-8", "replace")))
                errors += 1
                rejections += 1
                if out_of_errors():
                    break
                continue
            tried.append(_errored(errored, child.call_ref, Attempt(cand.endpoint["id"], cand.endpoint["provider"], "error", response.status, charged, raw[:120].decode("utf-8", "replace"))))
            rejected_by.add(cand.endpoint["provider"])
            errors += 1
            rejections += 1
            if not out_of_errors() and any(
                    _free_on_failure(c) and c.endpoint["provider"] not in rejected_by
                    and within_cap(c.endpoint["provider"]) for _, c in queue):
                continue
            raise ResolutionFailed("route_caller_fault", status_code=response.status, detail={
                "error": "route_caller_fault", "endpoint_id": ep["id"], "served_by": cand.endpoint["id"],
                "tried": [t.view() for t in tried], "charged_micro": spent,
                "message": f"{cand.endpoint['id']} rejected the request ({response.status}); "
                           + ("not retried elsewhere" if len(rejected_by) == 1 else "every free-on-failure provider rejected it too"),
                "provider_response": raw[:600].decode("utf-8", "replace")})
        if outcome.kind == "account_exhausted":
            tried.append(Attempt(cand.endpoint["id"], cand.endpoint["provider"], "skipped", response.status, charged,
                                 f"treg's account is used up ({outcome.detail})"))
            capacity_waits.append(CAPACITY_RETRY_AFTER_S)
            continue
        if outcome.kind == "error":
            errors += 1
            tried.append(_errored(errored, child.call_ref, Attempt(cand.endpoint["id"], cand.endpoint["provider"], "error", response.status, charged, raw[:120].decode("utf-8", "replace"))))
            if response.status == 429:
                limited, wait = _upstream_rate_limit(cand.endpoint["provider"], response, raw)
                if limited:
                    rate_limited[id(tried[-1])] = wait
            if out_of_errors():
                break
            if (health_rules.failed_status(response.status)
                    or health_rules.failure_body(cand.endpoint["provider"], response.status, raw)):
                retry_page(n, cand, child, response.status)
            continue
        if outcome.kind == "adapter_error":
            # An adapter that throws on unexpected provider output must not crash the parent after
            # a child already answered (and was audited OK): record it as an error attempt and let
            # the waterfall go on, so the worst case is a structured `route_failed` with `tried`.
            errors += 1
            tried.append(_errored(errored, child.call_ref, Attempt(cand.endpoint["id"], cand.endpoint["provider"], "error", response.status, charged,
                                 outcome.detail)))
            if out_of_errors():
                break
            continue
        doc, core = outcome.doc, outcome.core
        bounded_miss = (outcome.kind == "miss" and options.waterfall and plan.contract.question_miss_bound
                        and "question_miss" in outcome.why and set(outcome.why) <= {"question_miss", "adapter_miss"})
        if (outcome.kind == "hit" or bounded_miss) and plan.contract.row_filters:
            core, note = _strict_rows(plan.contract, plan.identity, given, core, options.strict_filters)
            if note is not None:
                strict_notes[id(cand)] = note
                outcome = replace(outcome, rows=note["kept"])
                if not note["kept"] and not bounded_miss:
                    # The provider answered and its call settles at its own price; none of its rows
                    # meets the filters, so the walk goes on as after a miss. `raw` keeps the body.
                    tried.append(Attempt(cand.endpoint["id"], cand.endpoint["provider"], "miss", response.status, charged,
                                         _strict_detail(note, options.strict_filters), ignored=ignored))
                    strict_emptied.append((cand, doc, core, raw))
                    if not options.waterfall:
                        winner = strict_emptied[0]
                        break
                    # One bound with the weak answers: at most MAX_WEAK_FALLBACKS more providers,
                    # later plain misses included.
                    weak_hits += 1
                    wall_seen = True
                    if weak_hits > MAX_WEAK_FALLBACKS:
                        break
                    continue
        if outcome.kind == "miss" and outcome.why == ("empty_core",) and _rows_left_out(plan.contract, cand.adapter, doc):
            # The provider sent rows and the adapter's row transform left every one out (a
            # platform's posts that name no account): the call settles at its own price, so it is
            # kept like an answer the row filters emptied, `raw` holding the body, and the walk goes
            # on as after a miss. A provider that sent no rows stays a plain miss.
            tried.append(Attempt(cand.endpoint["id"], cand.endpoint["provider"], "miss", response.status, charged,
                                 "none of the provider's rows is a row of the contract", ignored=ignored))
            strict_emptied.append((cand, doc, _empty_output(plan.contract), raw))
            if not options.waterfall:
                winner = strict_emptied[0]
                break
            continue
        if bounded_miss:
            # An answer only the question rules out (a wall page) is kept like a weak hit and
            # bounded like one: every provider often returns the same answer, and some bill it, so
            # the walk asks at most MAX_WEAK_FALLBACKS more and then returns the first such answer,
            # marked, if nothing better turned up. A provider that reported its own failure is not
            # an answer and stays a miss.
            tried.append(Attempt(cand.endpoint["id"], cand.endpoint["provider"], "weak", response.status, charged,
                                 f"question_miss: {plan.contract.question_miss}", ignored=ignored))
            if best is None:
                best = (0, (cand, doc, core, raw))
            wall_seen = True
            weak_hits += 1
            if weak_hits > MAX_WEAK_FALLBACKS:
                break
            continue
        if outcome.kind == "miss" and _billed_miss(cand.adapter, doc):
            # The provider charged for an answer that is no result (the target's own error
            # document): kept like an answer the row filters emptied, so a caller who paid for it
            # gets its body when nothing better turns up, and bounded like a wall, since every
            # other provider may return, and bill, the same document.
            tried.append(Attempt(cand.endpoint["id"], cand.endpoint["provider"], "miss", response.status, charged,
                                 outcome.detail or "the provider charged for an answer that is no result",
                                 ignored=ignored, answered=outcome.answered))
            strict_emptied.append((cand, doc, _empty_output(plan.contract), raw))
            if not options.waterfall:
                winner = strict_emptied[0]
                break
            weak_hits += 1
            wall_seen = True
            if weak_hits > MAX_WEAK_FALLBACKS:
                break
            continue
        if outcome.kind == "miss":
            tried.append(Attempt(cand.endpoint["id"], cand.endpoint["provider"], "miss", response.status, charged,
                                 outcome.detail, ignored=ignored, answered=outcome.answered))
            if options.waterfall:
                if wall_seen:
                    weak_hits += 1
                    if weak_hits > MAX_WEAK_FALLBACKS:
                        break
                continue
            if resume and not outcome.answered:
                break   # a page nobody fetched is not the last page: no winner, so `route_failed`
            if doc is None:
                answered_by.pop(id(cand), None)   # not JSON: the caller gets the router's `{}`
            winner = (cand, doc if doc is not None else {}, {}, raw)
            break
        if options.verify_strict:
            value = _check_key(check, core)
            repeat = value in checks
            if not repeat:
                remaining = max(0, options.max_cost_micro - spent - checks_held) if options.max_cost_micro is not None else None
                admitted = set(parent.quota_admissions)
                checks[value], check_cost = await _run_check(parent, check, core, remaining, pending, execute_child,
                                                             upstream_client, len(checks) + 1, person,
                                                             own_key=cand.tier == "credential")
                # A later check is another call to the same endpoint: it takes its own allowance.
                parent.quota_admissions.intersection_update(admitted | set(parent.quota_pending))
                spent += check_cost
                if checks[value].get("pending"):
                    checks_held += checks[value]["cost_micro"]
            verdict = checks[value]
            if _rejected(check, verdict, options.verify_accept):
                tried.append(Attempt(cand.endpoint["id"], cand.endpoint["provider"], "miss", response.status, charged,
                                     f"the check says {verdict['verdict']}", ignored=ignored,
                                     verification=None if repeat else verdict))
                failed_checks.append(verdict)
                if len(failed_checks) > MAX_WEAK_FALLBACKS:
                    break
                continue
        # A HIT that answers thinly is not the end of the search. `min_results` lets the caller say
        # how many rows make an answer; below it the waterfall keeps going and the best result so
        # far is kept, so a weak first provider can still win if nothing better turns up.
        n_rows = outcome.rows
        list_field = _list_field(plan.contract)
        have = n_rows if list_field else max(1, n_rows)
        # Under a merge the distinct rows of every answer so far are what the caller gets, so
        # they, not this answer alone, decide whether to keep looking.
        if options.merge and list_field:
            have = len(_merge_rows(list_field, [*answers, (cand, doc, core, raw)]))
        # `required_fields` says itself what makes the one record an answer, so it replaces the row count.
        weak = options.waterfall and have < options.min_results and not options.required_fields
        # `X-Treg-Route-Complete`: an answer carrying under half the contract's output fields is
        # weak like a short list (the fullest one wins if nothing better turns up), and an answer
        # whose subject identifier differs from the one asked waits for another provider to report
        # the same subject (`_confirms`): a renamed profile is confirmed, a match on someone else is not.
        # An answer without one of the caller's `required_fields` is thin the same way.
        thin = other = None
        if (options.complete or options.required_fields) and options.waterfall and not weak:
            # Subject first: a thin answer about another subject must never become the fullest
            # weak answer that wins when nothing better turns up.
            other = _other_subject(plan.contract, plan.identity, given, core) if options.complete else None
            thin = None if other else thin_why(core)
            if thin:
                n_rows = fullness(core)   # the fullest weak answer wins
        detail = (f"{have} < min_results {options.min_results}" if weak else f"thin answer: {thin}" if thin
                  else "reports another subject; needs a second provider" if other else "")
        tried.append(Attempt(cand.endpoint["id"], cand.endpoint["provider"], "weak" if weak or thin or other else "hit",
                             response.status, charged, detail, ignored=ignored))
        if other is not None:
            agreed = next((h for v, h in other_subject if _confirms(v, other)
                           and h[0].endpoint["provider"] != cand.endpoint["provider"]), None)
            if agreed is None:
                other_subject.append((other, (cand, doc, core, raw)))
                if len(other_subject) > MAX_WEAK_FALLBACKS:
                    break
                continue
            # The subject is confirmed; fullness still decides which answer the caller gets: the
            # earlier one when it is full enough, else this one, else neither ends the route and
            # the fuller of the two is kept as the weak fallback while the waterfall goes on.
            latest = (cand, doc, core, raw)
            full = next((h for h in (agreed, latest) if thin_why(h[2]) is None), None)
            if full is not None:
                answers.append(full)
                winner = full
                break
            for h in (agreed, latest):
                filled = fullness(h[2])
                if best is None or filled > best[0]:
                    best = (filled, h)
            answers.append(latest)
            weak_hits += 1
            if weak_hits > MAX_WEAK_FALLBACKS:
                break
            continue
        weak = weak or thin is not None
        if weak:
            if best is None or n_rows > best[0]:
                best = (n_rows, (cand, doc, core, raw))
            answers.append((cand, doc, core, raw))
            weak_hits += 1
            # Bounded like the error fallback, and for the same reason: a brief whose honest answer
            # IS one or two people (a lookup - "who runs engineering at X") never clears the bar, so
            # an unbounded rule walks the whole paid ladder on every such call.
            if weak_hits > MAX_WEAK_FALLBACKS:
                break
            continue
        if options.domain_strict and _email_domain_match(plan.identity, core) is False:
            tried[-1].outcome, tried[-1].detail = "weak", "email at another domain than the one asked"
            off_domain.append((cand, doc, core, raw))
            if len(off_domain) > MAX_WEAK_FALLBACKS:
                break
            continue
        if options.waterfall and _company_name_match(plan.contract, given, plan.identity, core) is False:
            # Asked by name alone, a hit whose name is another company's does not end the route: it
            # is weak, the walk goes on, at most MAX_WEAK_FALLBACKS more such hits, each attempt at
            # its own price. The first comes back unaltered, marked, when no hit names the company asked.
            tried[-1].outcome, tried[-1].detail = "weak", "names another company than the one asked"
            other_name.append((cand, doc, core, raw))
            if len(other_name) > MAX_WEAK_FALLBACKS:
                break
            continue
        if options.decisive:
            word = catalog_results.verdict(cand.endpoint["id"], response.status, raw)
            if word not in plan.contract.verdict_decisive:
                tried[-1].outcome, tried[-1].detail = "weak", f"verdict {word or 'none'} does not decide"
                undecided.append((cand, doc, core, raw))
                undecided_words.append(word or "")
                if len(undecided) > MAX_WEAK_FALLBACKS:
                    break
                continue
            decided_by = cand.endpoint["provider"]
        if options.confirm:
            # A hit counts once ANOTHER provider returns the same value (one provider's two
            # endpoints share a source). The earlier hit is the answer: it was the cheaper ask.
            value = str(core.get(plan.contract.confirm) or "").strip().lower()
            agreed = next((h for v, h in unconfirmed if v == value
                           and h[0].endpoint["provider"] != cand.endpoint["provider"]), None)
            if agreed is None:
                unconfirmed.append((value, (cand, doc, core, raw)))
                continue
            confirmed_by = cand.endpoint["provider"]
            answers.append(agreed)
            winner = agreed
            break
        answers.append((cand, doc, core, raw))
        winner = (cand, doc, core, raw)
        break
    else:
        walked_out = True
    # The cap ended the walk only when it left a candidate unasked and nothing else stopped it.
    hop_capped = cap_skipped and walked_out
    if hop_capped:
        _summarize(parent, route_rule={**((parent.route_summary or {}).get("route_rule") or {}),
                                       "route_stop": "max_hops"})
    hop_note = {"stopped_at_max_hops": plan.max_hops} if hop_capped else {}
    winner = winner or kept()
    if winner is None:
        if tried and len(rate_waits) == len(tried):
            wait = min(rate_waits)
            _summarize(parent, tried_count=len(tried))
            raise GatewayFailed("provider_rate_limited", status_code=429, detail={
                "error": "provider_rate_limited", "endpoint_id": ep["id"], "retry_after_s": wait,
                "tried": [t.view() for t in tried],
                "message": f"every candidate for {ep['id']} is at treg's rate limit; nothing was "
                           f"charged, try again in {wait} s"}, retry_after_s=wait)
        if rate_limited and spent == 0 and all(id(t) in rate_limited or id(t) in not_sent for t in tried):
            # Every request that left was answered by its provider's rate limit, and every other
            # candidate was stopped before sending (the cost ceiling, treg's rate window, the
            # team's own refusals): nothing failed and nobody answered the question, so the caller
            # gets the rate limit with the shortest wait anyone named, not a 502.
            waits = [w for w in rate_limited.values() if w is not None] + rate_waits
            wait = max(1, min(waits)) if waits else 1
            _summarize(parent, tried_count=len(tried))
            raise GatewayFailed("provider_rate_limited", status_code=429, detail={
                "error": "provider_rate_limited", "endpoint_id": ep["id"], "retry_after_s": wait,
                "tried": [t.view() for t in tried], "charged_micro": 0,
                "message": f"every provider asked for {ep['id']} answered with its rate limit; nothing "
                           f"was charged, try again in {wait} s"}, retry_after_s=wait)
        refusal = min(sponsor_refusals, default=None,
                      key=lambda exc: {"team": 0, "endpoint": 1}.get(exc.detail.get("limit_scope"), 2))
        if refusal and all(t.outcome == "skipped" for t in tried):
            _summarize(parent, tried_count=len(tried))
            raise refusal
        stop = _free_stop(ep, over_cap, tried) if over_cap is not None else {}
        if stop and all(t.outcome == "skipped" for t in tried):
            _summarize(parent, tried_count=len(tried))
            raise AuthorizationFailed("sponsored_over_cap", status_code=400, detail={
                "error": "sponsored_over_cap", "endpoint_id": ep["id"], "tried": [t.view() for t in tried], **stop})
        if team_busy and all(t.outcome == "skipped" for t in tried):
            # Only treg's own busy refusals stopped the call: answer that, with its Retry-After,
            # rather than a route_failed that blames the providers.
            _summarize(parent, tried_count=len(tried))
            raise team_busy[-1]
        if admission_refusals and all(t.outcome == "skipped" for t in tried):
            # Nothing ran: the refusal names a remedy, unlike a cost ceiling the caller may never have set.
            _summarize(parent, tried_count=len(tried))
            raise admission.routed_refusal(ep["id"], admission_refusals, [t.view() for t in tried])
        if request_refusals and all(t.outcome == "skipped" for t in tried):
            # Nothing ran, and changing that header or input would let a provider serve: say so.
            _summarize(parent, tried_count=len(tried))
            raise request_refusals[0]
        if tried and all(t.outcome == "skipped" for t in tried) and not (plan.max_hops is not None and hops()):
            # Under max_hops an attempt that was asked can still read as skipped (the provider's
            # account was out): a provider was asked, so it is route_failed below, not a ceiling.
            _summarize(parent, tried_count=len(tried))
            if capacity_waits and not cost_capped:
                wait = min(capacity_waits)
                raise ResolutionFailed("provider_capacity", status_code=503, detail={
                    "error": "provider_capacity_unavailable", "endpoint_id": ep["id"], "retry_after_s": wait,
                    "charged_micro": spent, "tried": [t.view() for t in tried],
                    "message": f"no provider can serve {ep['id']} right now: treg's own account is out of "
                               "capacity where `tried` says so; nothing about your plan or balance changed and "
                               f"nothing was charged. Try again in {wait} s, or use your own key"},
                    retry_after_s=wait)
            if quota_refusals and not cost_capped:
                first = quota_refusals[0]
                raise AuthorizationFailed(first.kind, status_code=first.status_code, detail={
                    **first.detail, "charged_micro": spent, "tried": [t.view() for t in tried]})
            raise ResolutionFailed("route_max_cost", status_code=402, detail={
                "error": "route_max_cost", "endpoint_id": ep["id"],
                "max_cost_micro": options.max_cost_micro, "charged_micro": spent,
                "tried": [t.view() for t in tried],
                "message": "no candidate fits the remaining cost ceiling; nothing was charged",
            })
        # One provider's failure does not turn the others' honest "nobody" into treg's 502: when at
        # least one provider answered a miss, the call is a miss, marked `incomplete` when a
        # provider on the way failed (its attempt says which), so a caller can ask again later.
        # Only a call where no provider answered at all is `route_failed`; a failure inside a 2xx is
        # no answer, though its attempt reads `miss`.
        outcome = "miss" if any(t.outcome == "miss" and t.answered for t in tried) else "error"
        incomplete = outcome == "miss" and any(t.outcome == "error" for t in tried)
        if incomplete:
            spent = _refund_errors(errored, pending, spent)
        if outcome == "miss":
            if refusal and refusal.detail.get("limit_scope") == "concurrency":
                stop = {}   # a free provider was only busy: waiting may answer for free, so do not offer the paid call
            free_stop = "free_call_max" if stop else "free_call_limit" if refusal else ""
            if free_stop == "free_call_limit":
                stop = _free_limit_stop(ep, refusal, tried)
            if free_stop:
                _summarize(parent, free_stop=free_stop, free_limit_scope=stop.get("limit_scope"))
            verification = None
            if options.verify:
                verification = failed_checks[-1] if failed_checks else _unchecked("no_hit")
                _note_verification(parent, verification)
            body_out = {"output": _empty_output(plan.contract), "raw": None,
                        "_treg": {"served_by": None, "outcome": "miss", "tried": [t.view() for t in tried], "charged_micro": spent,
                                  **({"incomplete": True} if incomplete else {}),
                                  **({"verification": verification} if verification is not None else {}),
                                  **({"capped": True} if cost_capped else {}),
                                  **stop,
                                  **hop_note,
                                  **(marked := marks({}, "miss")),
                                  **({"dropped": plan.dropped} if plan.dropped else {})}}
            note_missing(marked)
            # The event reads the empty answer the caller got, so its counts say 0 rather than
            # nothing (`rows: 0` on a people search that found no one).
            _summarize(parent, hit=False, tried_count=len(tried), output=body_out["output"])
            headers = {"X-Treg-Providers-Tried": ",".join(t.provider for t in tried), "X-Treg-Route-Outcome": "miss",
                       **({"X-Treg-Route-Incomplete": "true"} if incomplete else {}),
                       **({"X-Treg-Route-Capped": "true"} if cost_capped else {}),
                       **({"X-Treg-Route-Stopped": free_stop} if free_stop else {}), **_variant_header(plan)}
            return _json(body_out, 200, headers), spent
        _summarize(parent, tried_count=len(tried))
        raise GatewayFailed("route_failed", status_code=502, detail={
            "error": "route_failed", "endpoint_id": ep["id"], "tried": [t.view() for t in tried], "charged_micro": spent,
            "dropped": plan.dropped, **hop_note,
            "message": f"every candidate for {ep['id']} failed; nothing useful was charged" if spent == 0 else
                       f"every candidate for {ep['id']} failed"},
            # every attempt made was cut by treg's own read cap (the rest were skipped, never asked):
            # treg's limit, as on a direct call
            log_kind="response_buffer_limit"
            if too_large and too_large == sum(t.outcome != "skipped" for t in tried) else None)
    cand, doc, output, raw = winner
    served = cand.endpoint["id"]
    winner_attempt = next(t for t in reversed(tried)
                          if t.endpoint_id == served and t.outcome in ("hit", "weak", "miss"))
    winner_outcome = winner_attempt.outcome
    # An answer the question ruled out is no hit, even when nothing better turned up.
    ruled_out = winner_attempt.detail.startswith("question_miss")
    incomplete = False
    if winner_outcome == "miss" and any(t.outcome == "error" for t in tried):
        # The waterfall-off miss: the same rule as an all-miss walk (see the no-winner branch).
        incomplete, spent = True, _refund_errors(errored, pending, spent)
    upgrade, provider = None, cand.endpoint["provider"]
    served_ref = answered_by.get(id(cand))
    # The exact bytes this call hands back as `raw`, hashed as the archive hashes a body
    # (`archive.content_hash`): a reader takes an archived answer for this call only when its
    # `content_hash` is this one.
    if served_ref and (not isinstance(raw, bytes) or len(raw) > SERVED_CHECK_MAX
                       or not _delivered_as_received(raw, doc)):
        served_ref = None   # `raw` is delivered re-serialized; a value that changes breaks the link
    served_hash = hashlib.sha256(raw).hexdigest() if served_ref and isinstance(raw, bytes) else None
    if options.upgrade and winner_outcome == "hit" and not given.get(options.upgrade):
        remaining = max(0, options.max_cost_micro - spent - checks_held) if options.max_cost_micro is not None else None
        upgrade, better, upgrade_cost = await _run_upgrade(parent, ep, options.upgrade, output, remaining,
                                                           execute_child, upstream_client, pending,
                                                           own_key=cand.tier == "credential")
        spent += upgrade_cost
        if better is not None and options.verify_strict and (key := _check_key(check, better[0])) not in checks:
            remaining = max(0, options.max_cost_micro - spent - checks_held) if options.max_cost_micro is not None else None
            checks[key], check_cost = await _run_check(parent, check, better[0], remaining, pending,
                                                       execute_child, upstream_client, len(checks) + 1, person,
                                                       own_key=cand.tier == "credential")
            spent += check_cost
        if better is not None and options.verify_strict and _rejected(check, checks[key], options.verify_accept):
            # The first answer passed its check and stands.
            better, upgrade = None, {**upgrade, "upgraded": False, "reason": "check_rejected", "verification": checks[key]}
        if better is not None:
            output, doc, served, served_ref, served_hash = better
            provider = catalog_store.provider_for_id(served)
    merged_from: list[str] = []
    if options.merge and len(answers) > 1:
        # A LIST answer is the only shape a union makes sense for, and the caller has already been
        # charged for every attempt (`charged_micro` is the running sum) - so without this the
        # router throws away rows the team paid for.
        field = _list_field(plan.contract)
        if field:
            rows = _merge_rows(field, answers, plan.identity.get("limit"))
            contributed = [c.endpoint["id"] for c, _, core_i, _ in answers if (core_i.get(field) or [])]
            # The deduped union in attempt order whenever two providers contributed: an earlier
            # provider's row for the same person (with its details) leads, and a later provider's
            # own repeats count once, however many rows it returned.
            if len(contributed) > 1:
                output = {**output, field: rows}
                if "count" in plan.contract.output:
                    output["count"] = len(rows)
                merged_from = contributed
                served = merged_from[0]
                # `raw` stays the winner's body, so the link stays the winner's too: a reader of
                # the served answer must find the bytes the caller received, not the first rows.
    # Holders of the asked role now first, past holders last (`row.rank_by_role`), merged or not.
    if plan.contract.row_rank and output and isinstance(output.get(plan.contract.row_of), list):
        output = {**output, plan.contract.row_of: plan.contract.rank_rows(plan.identity, output[plan.contract.row_of])}
    # Every provider whose rows are in the answer: a merged row from one that ignored a filter
    # answers the looser question too.
    ignored = list(dict.fromkeys(k for c, _, core_i, _ in answers
                                 if c.endpoint["id"] in merged_from for k in c.ignored)) if merged_from else list(cand.ignored)
    strict_filtered = _sum_strict_notes([strict_notes[id(c)] for c, *_ in answers
                                         if c.endpoint["id"] in merged_from and id(c) in strict_notes]
                                        if merged_from else [strict_notes[id(cand)]] if id(cand) in strict_notes else [])
    # The rows answer a LOOSER question than the caller asked when the winner could not express a
    # filter. It is on the attempt, but no caller reads `tried[]` — say it where the answer is, and
    # on a header, or the agent post-filters nothing and never knows why the geography is wrong.
    # A found contact is not a confirmed one. When the contract says so and the provider did not
    # vouch for deliverability (`verified` absent or false — Hunter's `accept_all`, LeadMagic's
    # personal finder, every phone provider), say it where the agent reads the answer. A
    # suggestion only, unless the caller sent `X-Treg-Route-Verify`: then the check runs below.
    advice = (plan.contract.advice_unverified
              if plan.contract.advice_unverified and output and output.get("verified") is not True else "")
    advice_locked = False  # a check's disagree/skip advice wins over domain-mismatch advice
    verification = None
    if options.verify and check is not None and winner_outcome in ("hit", "weak"):
        # The find's holds stay open in `pending` while the check runs: a cancellation releases
        # them with everything else, and `run_routed` still closes each exactly once.
        verification = checks.get(_check_key(check, output))
        if verification is None:
            remaining = max(0, options.max_cost_micro - spent - checks_held) if options.max_cost_micro is not None else None
            verification, check_cost = await _run_check(parent, check, output, remaining, pending, execute_child,
                                                        upstream_client, len(checks) + 1, person,
                                                        own_key=cand.tier == "credential")
            spent += check_cost
        if verification["checked"] and not verification.get("pending"):
            advice = ""   # the verdict answers what the advice suggests
            if check.disagree_advice and output.get("verified") is True and verification["verdict"] != "valid":
                advice = check.disagree_advice   # the check wins; say so where the claim is read
                advice_locked = True
        elif check.skip_advice and verification.get("reason") == check.skip_reason:
            advice = check.skip_advice   # the caller asked; say why this hit was not checked
            advice_locked = True
    elif options.verify:
        verification = _unchecked("no_hit")   # a miss is never checked; say why
    _note_verification(parent, verification)
    marked = marks(output, winner_outcome)
    domain_match = marked.get("domain_match")
    if (domain_match is False and plan.contract.advice_domain_mismatch and not advice_locked):
        advice = plan.contract.advice_domain_mismatch
    ad_hashes_note = (_ad_hashes(output, plan.contract.ad_hashes, winner_outcome)
                      if options.ad_hashes else None)
    confirmation, decision = marked.get("confirmation"), marked.get("decision")
    note_missing(marked)
    # A child (or a merge) that answers more rows than the caller's sent `limit` still returns
    # every billed row: routed endpoints wrap the child's answer and never alter it. Disclose the
    # excess on `_treg` (and a header) instead of trimming. Only a limit the caller SENT counts —
    # a contract default is not a question anyone asked.
    limit_exceeded = None
    asked_limit = plan.identity.get("limit")
    if (isinstance(given, dict) and "limit" in given
            and isinstance(asked_limit, (int, float)) and not isinstance(asked_limit, bool)):
        list_field = _list_field(plan.contract)
        returned_n = len((output or {}).get(list_field) or []) if list_field else 0
        asked_n = int(asked_limit)
        if list_field and returned_n > asked_n:
            limit_exceeded = _limit_exceeded_note(
                asked=asked_n, returned=returned_n, served_by=served,
                merged=bool(merged_from), adapter=cand.adapter)

    # Routed X post search passes `q` to the child as written, and a child may answer posts that
    # fail the operators the caller wrote inline in it. Every billed row still reaches the caller;
    # `_treg.query_operators` counts the posts that fail each operator the rows' own fields decide.
    query_operators = None
    if (plan.contract.capability == "x.search.posts" and winner_outcome in ("hit", "weak")
            and isinstance(output, dict) and isinstance(given, dict)):
        query_operators = x_operators.check(given.get("q", plan.identity.get("q")), output.get("posts"))
    destinations = (P.goto_destinations((output or {}).get(_list_field(plan.contract)))
                    if plan.contract.capability.startswith("google.serp.") else [])

    paging_note = ""
    if getattr(cand.adapter, "paging", None) and not merged_from and output:
        # One provider's list continues only through that provider: a treg cursor replaces its token.
        # A token longer than CURSOR_MAX cannot be issued; leave it for _long_cursor to name on
        # _treg. Replacing it with null here would look like exhaustion and drop the raw path.
        issued = _next_cursor(cand, output.get("next_cursor"), given)
        token = output.get("next_cursor")
        if issued is not None or not (isinstance(token, str) and len(token) > CURSOR_MAX):
            output = {**output, "next_cursor": issued}
    elif not resume and not merged_from and output and _list_field(plan.contract) and output.get(_list_field(plan.contract)):
        # A list from a provider that cannot page: say which candidates for this question can,
        # rather than let a null cursor read as "no more rows".
        pageable = list(dict.fromkeys(c.endpoint["provider"] for c in plan.candidates
                                      if getattr(c.adapter, "paging", None)))
        if pageable:
            paging_note = (f"{served} does not page. For more rows than one answer, ask a provider that "
                           f"does with X-Treg-Route-Prefer: {','.join(pageable)} and follow output.next_cursor.")
    output, long_cursor = _long_cursor(output, cand.adapter, bool(merged_from))

    body_out = {"output": output or _empty_output(plan.contract), "raw": doc,
                "_treg": {"served_by": served, "provider": provider, "tier": cand.tier,
                          **({"merged_from": merged_from} if merged_from else {}),
                          **({"next_cursor": long_cursor} if long_cursor else {}),
                          **({"paging": paging_note} if paging_note else {}),
                          **({"advice": advice} if advice else {}),
                          **{k: marked[k] for k in ("domain_match", "name_match", "missing_fields") if k in marked},
                          "outcome": winner_outcome, "tried": [t.view() for t in tried], "charged_micro": spent,
                          **({"incomplete": True} if incomplete else {}),
                          **({"verification": verification} if verification is not None else {}),
                          **({"ad_hashes": ad_hashes_note} if ad_hashes_note is not None else {}),
                          **({"confirmation": confirmation} if confirmation is not None else {}),
                          **({"decision": decision} if decision is not None else {}),
                          **({"upgrade": upgrade} if upgrade is not None else {}),
                          **({"ordered_by": "quality" if ordered_on and quality else "price"} if options.quality else {}),
                          **({"capped": True} if cost_capped else {}),
                          **hop_note,
                          **({"ignored_filters": ignored} if ignored else {}),
                          **({"strict_filtered": strict_filtered} if strict_filtered else {}),
                          **({"limit_exceeded": limit_exceeded} if limit_exceeded else {}),
                          **({"query_operators": query_operators} if query_operators else {}),
                          **({"destinations": destinations} if destinations else {}),
                          **({"dropped": plan.dropped} if plan.dropped else {})}}
    _summarize(parent, served_by=served, tried_count=len(tried), output=body_out["output"],
               **({"merged_from": merged_from} if merged_from else {}),
               hit=False if ruled_out else {"hit": True, "weak": True, "miss": False}.get(winner_outcome),
               check_verdict=(verification or {}).get("verdict")
               if (verification or {}).get("checked") else None)
    parent.served_call_ref, parent.served_content_hash = served_ref, served_hash if served_ref else None
    return _json(body_out, 200, {"X-Treg-Served-By": served, "X-Treg-Providers-Tried": ",".join(t.provider for t in tried),
                                 **({"X-Treg-Merged-From": ",".join(merged_from)} if merged_from else {}),
                                 **({"X-Treg-Ignored-Filters": ",".join(ignored)} if ignored else {}),
                                 **({"X-Treg-Strict-Filtered": f"removed={strict_filtered['removed']},kept={strict_filtered['kept']}"}
                                    if strict_filtered else {}),
                                 **({"X-Treg-Limit-Exceeded":
                                     f"asked={limit_exceeded['asked']},returned={limit_exceeded['returned']}"}
                                    if limit_exceeded else {}),
                                 **({"X-Treg-Domain-Match": str(domain_match).lower()} if domain_match is not None else {}),
                                 **({"X-Treg-Route-Capped": "true"} if cost_capped else {}),
                                 **({"X-Treg-Route-Incomplete": "true"} if incomplete else {}),
                                 **({"X-Treg-Route-Confirmed": str(confirmation["confirmed"]).lower()} if confirmation else {}),
                                 **({"X-Treg-Route-Decided": str(decision["decided"]).lower()} if decision else {}),
                                 **({"X-Treg-Route-Upgraded": str(upgrade["upgraded"]).lower()} if upgrade else {}),
                                 **_variant_header(plan),
                                 "X-Treg-Route-Outcome": winner_outcome}), spent


_CHECK_REASONS = {"route_max_cost": "over_cost_limit", "route_no_candidate": "no_checker",
                  **{k: "spend_limit" for k in _GLOBAL_REFUSALS},
                  **{k: "not_allowed" for k in _CANDIDATE_LOCAL_FAILURES},
                  "org_endpoint_quota_exceeded": "quota_exceeded", "admission_denied": "not_allowed",
                  **{k: "checker_failed" for k in SUPPRESSION_REFUSALS}, "opted_out": "not_allowed"}


def _ended_by_opt_out(exc: CallFailure, own_key: bool) -> CallFailure | None:
    """Enforce mode: the failure that ends the whole routed call when a child asked with a value
    another child's answer gave was refused for the opt-out list, else None. The caller is told the
    answer was withheld; `own_key` says whether a provider may have charged the team."""
    if not suppression_answer.enforce_mode() or exc.kind not in _ENDS_ROUTE_FROM_ANSWER:
        return None
    if exc.kind == "opted_out_answer" and not own_key:
        return exc
    failure = suppression_answer.opted_out(own_key)
    failure.rule = exc.rule or exc.kind
    return failure


def _unchecked(reason: str) -> dict:
    return {"verdict": "unknown", "checked": False, "served_by": None, "cost_micro": 0, "reason": reason}


def _note_verification(parent: CallContext, verification: dict | None) -> None:
    if parent.routed_root is None and verification is not None:
        parent.routed_check_pending = bool(verification.get("pending"))
        parent.routed_check_reason = verification.get("reason")


def _check_key(check, output: dict) -> str:
    """One spelling per checked value, so two ways of writing a number are one check."""
    value = output.get(check.field)
    if check.name_from and check.field == "phone":
        value = P.with_country_code(value, "US")
    return call_events.normalize(check.field, value) or str(value or "").strip().lower()


def _rejected(check, verdict: dict, accept_only: bool) -> bool:
    """Whether a completed check makes the hit a miss. A check that could not run or is still
    pending never does. Under a variant rule's strict (`accept_only`) only an `accept` word passes."""
    if not verdict["checked"] or verdict.get("pending"):
        return False
    if accept_only and check.accept:
        return verdict["verdict"] not in check.accept
    return verdict["verdict"] in check.reject


async def _run_check(parent: CallContext, check, output: dict, remaining: int | None, pending: list,
                     execute_child, upstream_client, nth: int = 1, person: dict | None = None, *,
                     own_key: bool = False) -> tuple[dict, int]:
    """The contract's check on a hit, as an ordinary call: (`_treg.verification`, money it moved).
    `nth` counts this call's checks: the first child is `:v`, a later one `:v2`, `:v3`.

    Routed (`treg.people.email.verify`, its own waterfall) or direct, the check leaves its holds in
    the find's `pending`, closed with the find's own. Either way the caller's own key comes
    first, its limits and access rules apply, and a failure costs the find nothing: no check ran.
    In enforce mode a check refused for the opt-out list ends the find (`_ended_by_opt_out`);
    `own_key` says the find ran on the team's own key."""
    root = parent.routed_root or parent
    if _async_budget_exhausted(root):
        root.routed_budget_exhausted = True
        return _unchecked("budget_exhausted"), 0
    cat = catalog_store.load()
    ep = cat.by_id.get(check.endpoint)
    value = output.get(check.field)
    if ep is None or not isinstance(value, str) or not value.strip():
        return _unchecked("no_checker"), 0
    if check.when and not P.evaluate(check.when, {check.field: value}):
        return _unchecked(check.skip_reason), 0
    excluded = {p.strip().lower() for k, v in parent.input.options.route if k == EXCLUDE_HEADER
                for p in v.split(",")}
    if ep["provider"].lower() in excluded:
        return _unchecked("excluded"), 0   # the caller ruled this checker out
    if check.name_from:
        # The check compares the hit with a person's name, so the name comes first.
        person = {} if person is None else person
        name_cost = 0
        if not person.get("full_name") and "name_lookup" not in person:
            budget = remaining
            access = await _check_access(ep, parent.input.caller,   # a name is no use without the check it is for
                                         parent.input.route or parent.endpoint_id)
            if access["tier"] in ("none", "restricted"):
                return _unchecked("no_checker" if access["tier"] == "none" else "not_allowed"), 0
            if remaining is not None and access.get("metered"):
                budget = remaining - _check_price(cat, ep)
                if budget < 0:
                    return _unchecked("over_cost_limit"), 0
            person["name_lookup"] = True   # asked once a call, found or not
            person["full_name"], name_cost = await _find_name(parent, check.name_from, person, budget, pending,
                                                              execute_child, upstream_client, own_key=own_key)
        if not _whole_name(person.get("full_name")):
            return {**_unchecked("no_name"), "cost_micro": name_cost}, name_cost
        if remaining is not None:
            remaining = max(0, remaining - name_cost)
        view, cost = await _run_check(parent, replace(check, name_from=""), {**output, "full_name": person["full_name"]},
                                      remaining, pending, execute_child, upstream_client, nth, person,
                                      own_key=own_key)
        return {**view, "cost_micro": view["cost_micro"] + name_cost}, cost + name_cost
    routed = ep.get("kind") == "routed"
    if routed:
        query, body = {}, {check.field: value}
    else:
        adapter = cat.adapters.get(ep["id"])
        contract = cat.contracts.get(ep.get("capability"))
        if adapter is None or not adapter.verified or contract is None:
            return _unchecked("no_checker"), 0
        identity, variant = canonical_identity(contract, {check.field: value, "full_name": output.get("full_name")})
        if variant is None:
            return _unchecked("no_checker"), 0
        query, body = adapter.to_upstream(identity, variant)
    prefer = ((PREFER_HEADER, ",".join(check.prefer)),) if routed and check.prefer else ()
    child = _attempt(CallContext(input=_child_input(parent, ep, query, body, remaining, prefer),
                                 call_ref=f"{parent.call_ref}:v{nth if nth > 1 else ''}", meta=parent.meta,
                                 deferred_settles=pending,
                                 routed_allowance=parent.routed_allowance,
                                 routed_root=root,
                                 quota_admissions=parent.quota_admissions,
                                 quota_pending=parent.quota_pending))
    before = len(pending)
    try:
        response = await execute_child(child, upstream_client)
        raw = await _read(response)
    except CallFailure as exc:
        if (ended := _ended_by_opt_out(exc, own_key)) is not None:
            raise ended from None
        for item in pending[before:]:
            item.billable = False
        return _unchecked(_CHECK_REASONS.get(exc.kind, "checker_failed")), 0
    except Exception:
        for item in pending[before:]:
            item.billable = False
        log.warning("check %s failed after %s", check.endpoint, parent.call_ref, exc_info=True)
        return _unchecked("checker_failed"), 0
    _note_cost_evidence(child, response.status, int(_header(response, "X-Treg-Cost-Micro") or 0))
    try:
        doc = json.loads(raw)
    except ValueError:
        doc = None
    if routed:
        meta = (doc.get("_treg") or {}) if isinstance(doc, dict) else {}
        if response.status == 202 and meta.get("outcome") == "pending":
            # Still running after the routed wait (BounceBan `verifying`): its hold stays with the
            # async worker, which settles or releases it; nothing of it is charged now.
            # Forward the child's async poll descriptor so the caller can resume without digging
            # through GET /calls/{call_id}; cost_micro is the hold (reserved), not a settled charge.
            view = {"verdict": "unknown", "checked": True, "served_by": meta.get("served_by"),
                    "cost_micro": int(meta.get("reserved_micro") or 0), "pending": True,
                    "call_id": meta.get("call_ref")}
            if isinstance(meta.get("async"), dict):
                view["async"] = meta["async"]
            return view, 0
        cost = int(_header(response, "X-Treg-Cost-Micro") or 0)
        served = meta.get("served_by")
        if not 200 <= response.status < 300 or meta.get("outcome") not in ("hit", "weak", "miss"):
            return {**_unchecked("checker_failed"), "cost_micro": cost}, cost
        word = (catalog_results.verdict(served, 200, json.dumps(doc.get("raw")).encode())
                if served and meta.get("outcome") != "miss" else None)
        return {"verdict": word or "unknown", "checked": True, "served_by": served, "cost_micro": cost}, cost
    cost = int(_header(response, "X-Treg-Cost-Micro") or 0)
    adapter = cat.adapters[ep["id"]]
    try:
        missed = doc is None or adapter.is_miss(doc)
    except Exception:  # noqa: BLE001 - an unreadable answer is a failed check
        missed = True
    if not 200 <= response.status < 300 or missed:
        return {**_unchecked("checker_failed"), "cost_micro": cost}, cost
    word = catalog_results.verdict(ep["id"], response.status, raw)
    return {"verdict": word or "unknown", "checked": True, "served_by": ep["id"], "cost_micro": cost}, cost


def _full_name(fields: dict) -> str | None:
    """The full name these fields state: `full_name`, or both parts joined. None when it is only the
    one part that is there, which can be two words (a first name `Mary Ann`, a last name `De La Cruz`)."""
    full, first, last = (" ".join(v.split()) if isinstance(v := fields.get(k), str) else ""
                         for k in ("full_name", "first_name", "last_name"))
    if first and last:
        return full or f"{first} {last}"
    return full if full and full.casefold() != (first or last).casefold() else None


def _whole_name(name) -> bool:
    """Whether a name can rule a number out: TrestleIQ reads a lone word as a surname, so a first name
    alone (`Jon`), or with an initial (`Jon S.`), would reject the person's own number."""
    words = name.split() if isinstance(name, str) else []
    return len(words) >= 2 and len(words[-1].strip(".")) > 1


def _check_price(cat, ep: dict) -> int:
    """What the check reserves on treg's key, in micro-dollars, margin included."""
    return with_margin(cost_at(cat.cost_view(ep.get("cost"), ep["provider"]), {}, cat.adapters.get(ep["id"])) or 0)


async def _check_access(ep: dict, caller, route: str | None) -> dict:
    """Which credential the check itself would run on, as catalog access answers it for this endpoint.
    A team tool on the provider's host counts only where it covers the endpoint's path."""
    from .access import catalog_endpoint_access   # it imports this module
    try:
        async with session_maker() as db:
            return await catalog_endpoint_access(endpoint_id=ep["id"], authorization_method="", caller=caller, db=db,
                                                 route=route)
    except CallFailure as exc:
        return {"tier": "restricted" if exc.kind in _CANDIDATE_LOCAL_FAILURES else "none"}


async def _find_name(parent: CallContext, endpoint: str, person: dict, remaining: int | None, pending: list,
                     execute_child, upstream_client, *, own_key: bool = False) -> tuple[str | None, int]:
    """The full name of the person a find asked about, from the routed `endpoint`, as an ordinary
    linked child `:n`: (name or None, money it moved). Like the check, it leaves its holds in the
    find's `pending`, and a failure costs the find nothing."""
    ep = catalog_store.load().by_id.get(endpoint)
    key = next((k for k in ("linkedin_url", "email") if person.get(k)), None)
    if ep is None or key is None:
        return None, 0
    ceiling = NAME_MAX_COST_MICRO if remaining is None else min(remaining, NAME_MAX_COST_MICRO)
    # A provider the caller excluded is not asked for the name either.
    exclude = tuple((k, v) for k, v in parent.input.options.route if k == EXCLUDE_HEADER)
    child = _attempt(CallContext(input=_child_input(parent, ep, {}, {key: person[key]}, ceiling, exclude),
                                 call_ref=f"{parent.call_ref}:n", meta=parent.meta, deferred_settles=pending,
                                 routed_allowance=parent.routed_allowance,
                                 routed_root=parent.routed_root or parent,
                                 quota_admissions=parent.quota_admissions,
                                 quota_pending=parent.quota_pending))
    before = len(pending)
    try:
        response = await execute_child(child, upstream_client)
        doc = json.loads(await _read(response))
    except Exception as exc:  # no name is no check, never a failed find
        if isinstance(exc, CallFailure) and (ended := _ended_by_opt_out(exc, own_key)) is not None:
            raise ended from None
        for item in pending[before:]:
            item.billable = False
        if not isinstance(exc, CallFailure):
            log.warning("name lookup %s failed after %s", endpoint, parent.call_ref, exc_info=True)
        return None, 0
    cost = 0 if response.status == 202 else int(_header(response, "X-Treg-Cost-Micro") or 0)
    _note_cost_evidence(child, response.status, cost)
    if response.status == 202:
        return None, 0   # still running: its hold settles with its own task
    found = (doc.get("output") or {}) if 200 <= response.status < 300 and isinstance(doc, dict) else {}
    return _full_name(found), cost


def _name_key(name) -> str | None:
    """First initial and last word, folded: `Bill Gates` and `William H. Gates` are one person's name."""
    words = re.sub(r"[^a-z ]+", " ", unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode().lower()).split() \
        if isinstance(name, str) else []
    return f"{words[0][0]}|{words[-1]}" if len(words) >= 2 else None


async def _run_upgrade(parent: CallContext, ep: dict, key: str, output: dict, remaining: int | None,
                       execute_child, upstream_client, pending: list, *,
                       own_key: bool = False) -> tuple[dict, tuple | None, int]:
    """`X-Treg-Route-Upgrade`: the hit named a stronger identity (a LinkedIn URL for an email), so ask
    this same routed endpoint again by that key alone, its providers in order of measured quality.
    Its answer replaces the first only when it is a hit about the same person (the contract's name
    agrees); otherwise the first, already-paid answer stands. Returns (`_treg.upgrade`, the
    replacing (output, raw, served_by, served child call ref, its body hash) or None, money it moved). A failure costs the first answer nothing.
    In enforce mode its holds wait in the find's `pending`, so a find that ends on the opt-out list
    after it charges neither, and its own refusal for the list ends the find."""
    value = output.get(key)
    if not isinstance(value, str) or not value.strip():
        return {"upgraded": False, "via": key, "reason": f"no_{key}"}, None, 0
    enforced = suppression_answer.enforce_mode()
    child = CallContext(input=_child_input(parent, ep, {}, {key: value}, remaining, ((QUALITY_HEADER, "1"),)),
                        call_ref=f"{parent.call_ref}:u", meta=parent.meta,
                        deferred_settles=pending if enforced else None,
                        routed_allowance=parent.routed_allowance,
                        routed_root=parent.routed_root or parent)
    try:
        response = await execute_child(child, upstream_client)
        doc = json.loads(await _read(response))
    except CallFailure as exc:
        if (ended := _ended_by_opt_out(exc, own_key)) is not None:
            raise ended from None
        return {"upgraded": False, "via": key, "reason": exc.kind}, None, 0
    except Exception:
        log.warning("upgrade by %s failed after %s", key, parent.call_ref, exc_info=True)
        return {"upgraded": False, "via": key, "reason": "failed"}, None, 0
    cost = int(_header(response, "X-Treg-Cost-Micro") or 0)
    meta = (doc.get("_treg") or {}) if isinstance(doc, dict) else {}
    view = {"via": key, "served_by": meta.get("served_by"), "cost_micro": cost}
    if not 200 <= response.status < 300 or meta.get("outcome") != "hit":
        return {**view, "upgraded": False, "reason": "no_hit"}, None, cost
    found = doc.get("output") or {}
    if "full_name" in output and _name_key(found.get("full_name")) != _name_key(output.get("full_name")):
        return {**view, "upgraded": False, "reason": "other_name"}, None, cost
    return {**view, "upgraded": True}, ({**output, **{k: v for k, v in found.items() if v is not None}},
                                        doc.get("raw"), meta.get("served_by"), child.served_call_ref,
                                        child.served_content_hash), cost


def _asked(child: CallContext) -> bool:
    """Whether a routed child counts as a provider asked, for a rule's `max_hops`: the transport
    began writing its request (`dispatched`, so not one that never got a connection), its archived
    answer was served, or an overflow aggregator relayed the provider's own answer (served, or the
    provider's refusal or empty account; not the aggregator's own refusal)."""
    return (child.dispatched or child.cached or child.overflow_vendor_answered
            or child.credential_tier == "platform-overflow")


def _by_quality(queue: list, quality, slice_: str) -> list:
    """`route_quality.by_quality` inside each credential band, in the plan's band order: the
    team's own key, then keyless free rows, then treg's paid key. Quality never moves a paid row
    ahead of the team's key or a free one."""
    key = lambda item: item[1].endpoint["id"]  # noqa: E731
    out: list = []
    for band in _BANDS:
        out += route_quality.by_quality([item for item in queue if _band(item[1]) == band], key, quality, slice_)
    return out


_BANDS = ("own", "anonymous", "platform")


def _band(cand: Candidate) -> str:
    return "own" if cand.tier in ("tool", "credential") else "anonymous" if cand.tier == "anonymous" else "platform"


def _note_call(parent: CallContext, plan: Plan, cand: Candidate, child: CallContext, tried: list) -> None:
    """Which order each provider actually reached came from. `route_order` names the first's;
    `route_retry_order` the first later one the contract's own order would not have reached next.
    A child counts only when its request left for the provider or its archived answer was served
    (`reached_provider`), never when a local gate refused it. Each order is read from its first
    candidate not yet passed over, and every earlier attempt is passed over, reached or not."""
    if not child.reached_provider:
        return
    route = dict((parent.route_summary or {}).get("route_rule") or {})
    called = cand.endpoint["id"]
    passed = {t.endpoint_id for t in tried}
    if called in passed:  # a continued page asked again: no order chose it twice
        if "route_order" in route:
            return
        passed.discard(called)

    def next_in(order: str) -> str | None:
        return next((e for e in plan.orders.get(order, ()) if e not in passed), None)
    if not plan.orders:
        source = "header"  # the caller's own X-Treg-Route-Prefer order
    else:
        source = "default" if called == next_in("default") else "rule" if called == next_in("rule") else "quality"
    if "route_order" not in route:
        route["route_order"] = source
    elif source not in ("default", "header") and "route_retry_order" not in route:
        route["route_retry_order"] = source
    else:
        return
    _summarize(parent, route_rule=route)


class _Inexact(ValueError):
    pass


def _unique_keys(pairs: list) -> dict:
    out = dict(pairs)
    if len(out) != len(pairs):
        raise _Inexact("duplicate key")
    return out


def _exact_float(text: str) -> float:
    value = float(text)
    if not math.isfinite(value):
        raise _Inexact("non-finite number")
    spelling = repr(value)
    if spelling != text and Decimal(spelling) != Decimal(text):
        raise _Inexact("rounded number")
    return value


def _no_constant(text: str):
    raise _Inexact(text)


def _same_json(received, doc) -> bool:
    """Python equality alone treats true as 1 and false as 0, even inside containers."""
    kind = type(received)
    if kind is not type(doc):
        return False
    if kind is dict:
        if len(received) != len(doc):
            return False
        for key, value in received.items():
            if key not in doc or not _same_json(value, doc[key]):
                return False
        return True
    if kind is list:
        return len(received) == len(doc) and all(map(_same_json, received, doc))
    return received == doc


def _delivered_as_received(raw: bytes, doc) -> bool:
    """Only link a child whose JSON survives delivery as `raw`. `child_outcome` supplies a
    json.loads tree and `_json` writes floats with repr, so check that spelling as we parse."""
    try:
        # json.loads(bytes) uses surrogatepass. Invalid literal surrogates can merge when escaped.
        text = raw.decode(json.detect_encoding(raw))
        received = json.loads(text, parse_float=_exact_float, parse_constant=_no_constant,
                              object_pairs_hook=_unique_keys)
        return _same_json(received, doc)
    except Exception:  # noqa: BLE001 - an undecidable body only loses its link
        return False


def _summarize(parent: CallContext, **outcome) -> None:
    """What the router decided, for the parent's call event (service.py `_routed_event`)."""
    parent.route_summary = {**(parent.route_summary or {}), **outcome}


def _audit_parent(parent: CallContext, ep: dict, status: int, charged: int, client: str, *,
                  duration_ms: int | None) -> None:
    if parent.input.sponsored is not None:
        return
    c = parent.input.caller
    audit.record_call(org_id=c.org_id, user_email=c.email, tool_name=ep["id"], method="POST", path=ep["path"],
                      status_code=status, client=client,
                      api_key_id=c.api_key_id, api_key_name=c.api_key_name,
                      api_key_prefix=c.api_key_prefix,
                      # The tag columns too: a pinned caller's history is filtered on them, so a
                      # routed parent row without its pin would hide the caller's own call.
                      telemetry={"call_ref": parent.call_ref, "endpoint_id": ep["id"], "provider": "treg",
                                 "credential_tier": "routed", "cost_charged_micro": charged,
                                 "duration_ms": duration_ms, "route_cost_hit": _cost_hit(parent, status),
                                 # Which child's answer the caller received; None for a miss/failure.
                                 "served_call_ref": parent.served_call_ref,
                                 "served_content_hash": parent.served_content_hash,
                                 **_tag_telemetry(parent.meta)})


def _cost_hit(parent: CallContext, status: int) -> bool | None:
    """`CallRecord.route_cost_hit`: the verdict of a routed root that answered, when its charge is
    evidence (`_note_cost_evidence`); a nested routed call's charge is part of its root's."""
    if (parent.routed_root is not None or parent.route_cost_unfit or status != 200
            or _sent_on_own_key(parent)):
        return None
    return (parent.route_summary or {}).get("hit")


def _json(value, status: int, headers: dict[str, str]) -> UpstreamResponse:
    body = jsontext.dumps_bytes(value, separators=(",", ":"))

    async def _one():
        yield body

    async def _closed():
        return None
    raw = [(b"content-length", str(len(body)).encode()), (b"content-type", b"application/json")]
    raw += [(k.lower().encode("latin-1"), v.encode("latin-1")) for k, v in headers.items()]
    return UpstreamResponse(status, tuple(raw), _one(), _closed)
