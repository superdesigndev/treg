"""The staged, framework-neutral proxied-call use case."""

from __future__ import annotations

import asyncio
import dataclasses
from decimal import ROUND_DOWN, Decimal
import json
import logging
import time
from types import SimpleNamespace
from urllib.parse import parse_qsl, quote, urlencode, urlsplit

import httpx

from ... import analytics, archive, audit, call_variant, jsontext, oauth, oauth_providers
from ... import policy as extension_policy
from ...application import hub as hub_app
from ...application.hub import runner as hub_runner
from ...application.hub import limits as hub_limits
from ...client_identity import _norm_client, mcp_host_of
from ...config import get_settings
from ...ids import new_id, new_sponsored_call_id
from ...domain.catalog import outcome as catalog_outcome
from ...domain.catalog import reported_charge
from ...domain.catalog import results as catalog_results
from ...domain.catalog import store as catalog_store
from ...domain.money import with_margin
from ...domain import provider_resources
from ...infra import credential_cipher, money_admission, org_endpoint_quota, own_key_credit
from ...infra.db import answers_db_busy, session_maker
from ...models import Secret
from ...timeutil import utcnow_naive
from ...domain.capacity import marks as capacity_marks
from ...domain.capacity import rate_observe
from ...domain.capacity import signatures as capacity_signatures
from ...domain.capacity.fair_share import NO_SLOT, ShareBusy, fair_share
from ...domain.capacity.fair_share import RETRY_AFTER_S as RETRY_AFTER_SHARE_S
from ...domain.capacity.view import view as capacity_view
from ...infra.upstream.inflight import RETRY_AFTER_S as RETRY_AFTER_INFLIGHT_S
from ...infra.upstream.inflight import UpstreamBusy, inflight as upstream_inflight
from ...infra.upstream.limiter import limiter as provider_limiter
from ...infra.upstream.relay import (
    identify_as_treg, readable_encodings_only, relay, scope_shared_idempotency_key, tag_partner, tag_shared_client)
from ...infra.upstream import relay as relay_module
from ...infra import org_traffic
from .. import asynctasks as async_task_app
from .. import call_events as call_event_app
from .. import call_object_writer
from .. import media as media_app
from .. import team_accounts as team_accounts_app
from ...domain import asynctasks as asynctasks_rules
from . import (admission, call_errors, keyslots, resource_facts, suppression, suppression_observe, suppression_rehearse,
               team_config, trial)
from . import suppression_answer, suppression_paid
from . import controls
from . import sponsored as sponsored_call
from .authorize import authorize_call, return_daily_slot, take_end_user_slot
from .controls import Control
from .evidence import (
    _ERROR_BODY_SLICE,
    _ERROR_CALLER_BODY_MAX,
    _ERROR_MASKING_FAILED,
    _ERROR_RESPONSE_MAX,
    _caller_request_snippet,
    _decompress_for_scan,
    _error_response_evidence,
    _redact_snippet,
    _ERROR_SCAN_MAX,
    UNSCANNABLE_ERROR_BODY,
    _safe_secret_renderings,
    AnswerMask,
    READABLE_ENCODINGS,
    answer_mask,
    hide_issued_tokens,
    platform_answer_mask,
    redact_error_response,
)
from .idempotency import (
    IDEMPOTENCY_HEADER, _hold_claim_lease, _store_idempotent, is_idempotency_receipt, lost_replay, open_answer_replay,
)
from .intake import _parse_call_meta, _tag_telemetry, for_end_user, prepare_call_intake
from .reserve import (
    LIMIT_CHECK_UNAVAILABLE,
    _enforce_tag_budgets,
    _platform_reserve,
    backpressure_admit,
)
from .resolve import (
    END_USER_HEADER,
    MarketplaceCall,
    QueryValues,
    _billed_marketplace,
    _catalog_endpoint_for,
    _document_value,
    _managed_values,
    _normalize_scheme,
    _oauth_billed_provider,
    _request_body_document,
    _resolve_call,
    own_key_fallback_offered,
    provider_paused,
    resolve_call_target,
    resolve_marketplace_target,
    resolve_end_user,
    vendor_path_endpoint,
)
from . import overflow as overflow_cycle
from . import route as routed
from .settle import (
    _finish_cancelled_call as finish_cancelled_call,
    _note_capacity_recovery,
    _note_capacity_signal,
    _observed_cost_micro,
    answered_submission_charge_micro,
    rejected_submission_charge_micro,
    _peek_stream_head,
    _platform_settle,
    _read_whole_if_small,
    _record_first_call,
    _read_evidence,
    _copy_stream,
    _mask_spool,
    _PLATFORM_BODY_MAX,
)
from .types import (
    CONTROL_HEADER_PREFIX,
    FAILURE_KINDS,
    SUPPRESSION_REFUSALS,
    AuthorizationFailed,
    CallContext,
    CallFailure,
    CallInput,
    ClientInfo,
    FinalizationState,
    GatewayFailed,
    ResolutionFailed,
    UpstreamRequest,
    UpstreamResponse,
)
from ...domain import money as ledger  # noqa: F401 - tests patch the money module through service.ledger


_UNREAD = object()


class _ApplicationRequest:
    def __init__(self, context: CallContext) -> None:
        self.context = context
        self.method = context.input.method
        self.raw_rest = context.input.raw_rest
        self.raw_query = context.input.raw_query
        self.headers = _HeaderView(context.input.raw_headers)
        self.query_params = QueryValues(context.input.query_items)
        self.body = context.input.body.read
        self.stream = context.input.body.stream
        self.read_at_most = getattr(context.input.body, "read_at_most", None)
        self.scan_read: object = _UNREAD
        self.caller = context.input.caller
        self.client_ip = context.input.origin.ip
        self.has_body = _has_body(context.input.raw_headers)
        self.state = SimpleNamespace(
            idem_claim=context.idempotency,
            call_audited=context.audited,
            call_cost_micro=context.cost_micro,
        )
        self.db = session_maker()
        self.lease: asyncio.Task | None = None
        self.backpressure = None  # the team's place while it is throttled, released at the end
        self.answered: suppression_rehearse.Answered | None = None


_TASK_ANSWER_MAX = 2 * 1024 * 1024


def _served_response(served: dict, body: bytes) -> UpstreamResponse:
    """A stored answer in the relay's own clothes: an already-buffered UpstreamResponse carrying
    the cache headers. Content-length matches the bytes actually sent; nothing upstream to close."""
    async def _body():
        yield body

    async def _close() -> None:
        return None

    headers = [(b"content-length", str(len(body)).encode())]
    if served.get("media_type"):
        headers.append((b"content-type", served["media_type"].encode("latin-1", "replace")))
    headers += [
        (b"x-treg-cache", b"hit"),
        (b"x-treg-fetched-at", (served["fetched_at"].isoformat() + "Z").encode()),
        (b"x-treg-age", str(served["age_s"]).encode()),
    ]
    return UpstreamResponse(status=served["status_code"], raw_headers=tuple(headers),
                            body_stream=_body(), close=_close)


def _echoes_own_credential(tool, secrets, body: bytes) -> bool:
    """True when a team's OWN credential appears in the answer (a vendor that quotes the key back,
    a token in a profile response): such an answer must never enter the archive, where it could
    be served to another team. Fails CLOSED when the credentials cannot be rendered."""
    renderings = _safe_secret_renderings(tool, secrets)
    if renderings is None:
        return True
    return any(r and r.encode("utf-8", "replace") in body for r in renderings)


def _identity_encoded(response: UpstreamResponse) -> bool:
    """Stored bytes must be the answer, not a compressed transport of it: a served hit carries no
    Content-Encoding. The relay asks for identity; this refuses to record if a vendor ignored it."""
    enc = next((v.decode("latin-1").strip().lower() for k, v in response.raw_headers
                if k.lower() == b"content-encoding"), "")
    return enc in ("", "identity")


async def execute_call(context: CallContext, upstream_client: httpx.AsyncClient) -> UpstreamResponse:
    request = _ApplicationRequest(context)
    response = None
    try:
        with credential_cipher.call_scope():
            response = await _execute_call(request, upstream_client)
        suppression_rehearse.sample(request.answered, response)
        suppression_observe.observe(request.answered, response)
        return response
    except CallFailure as exc:
        _log_unaudited_child(request, exc.status_code, failure=exc)
        raise
    except Exception as exc:
        if answers_db_busy(exc):
            _log_unaudited_child(request, 503, kind="db_pool")
        else:
            _log_unaudited_child(request, 500, kind="unexpected_exception")
        raise
    finally:
        if request.lease is not None:
            request.lease.cancel()
        if request.backpressure is not None:
            request.backpressure.release()
        context.idempotency = request.state.idem_claim
        context.audited = request.state.call_audited
        context.cost_micro = request.state.call_cost_micro
        try:
            await request.db.close()
        finally:
            await sponsored_call.finish(context, response)


def refuse_on_gateway(org) -> None:
    """A gateway spends this team's balance and may run a call at this moment: one run here too would be paid
    for twice, or by nobody."""
    if org.on_gateway:
        raise AuthorizationFailed("team_on_gateway", status_code=409, detail={
            "error": "team_on_gateway",
            "message": "this team's calls run on its own gateway: send the call to the gateway's address"})


def _log_unaudited_child(request: _ApplicationRequest, status: int, *,
                         failure: CallFailure | None = None, kind: str | None = None) -> None:
    """A root's unaudited failure is recorded by `run.run_call`'s exit; a child (a routed
    candidate, check, upgrade or poll, a hub step) never reaches it, and its parent may still
    answer."""
    try:
        context = request.context
        if request.state.call_audited or not call_event_app.ref_parts(context.call_ref)[1]:
            return
        mk = context.marketplace
        call_errors.emit(
            status, org_id=context.input.caller.org_id, call_ref=context.call_ref,
            road="catalog" if mk is not None else "unresolved",
            endpoint_id=mk.endpoint_id if mk is not None else None,
            provider=mk.provider if mk is not None else None,
            tier=mk.tier if mk is not None else None,
            refused_by=_refusal_kind(status) if failure is not None else None,
            failure=failure, kind=kind, answered=False)
    except Exception:  # noqa: BLE001 - runs inside execute_call's handler: never replace its failure
        pass


def _settled_free_failure(context: CallContext, upstream_failed: str | None, charged: int) -> bool:
    """A 2xx failing `expect` whose settlement committed at zero and paid the provider nothing. An
    unconfirmed settlement (its commit raised after the ledger may have written) is not known to be
    free, and a provider-reported cost the team's balance could not cover still cost the provider."""
    return (bool(upstream_failed) and charged == 0 and context.settled_free
            and context.finalization is FinalizationState.FINALIZED)


def _replay_endpoint(rest: str, request) -> dict | None:
    """The catalog row a replayed target names, by id or by `<provider>/<path>`; None otherwise."""
    if (ep := _catalog_endpoint_for(rest)) is not None:
        return ep
    try:
        found = vendor_path_endpoint(rest, request.method, request.query_params)
    except CallFailure:
        return None
    return found[0] if found is not None else None


def _intake_endpoint(rest: str, request) -> dict | None:
    """What a call is checked as, where that is known without the database: a catalog id, a
    `<provider>/<path>` or a full URL. A team's own tool by name is known only after resolution."""
    norm = _normalize_scheme(rest)
    if norm.startswith(("http://", "https://")):
        return suppression.endpoint_for_upstream(norm, request.method, request.query_params)
    return _replay_endpoint(rest, request)


async def _read_scannable(request: _ApplicationRequest) -> bytes | None:
    """The caller's body when it is within the opt-out scan limit; None when it is longer, read
    no further than one byte past the limit where the body source allows it (not at all when its
    declared length is over). Read once: an over-limit body is never read again."""
    if request.scan_read is _UNREAD:
        limit = get_settings().suppression_request_max_bytes
        if suppression.declared_too_large(request.headers.get("content-length")):
            request.scan_read = None
        elif request.read_at_most is not None:
            request.scan_read = await request.read_at_most(limit)
        else:
            body = await request.body()
            request.scan_read = body if len(body) <= limit else None
    return request.scan_read


@dataclasses.dataclass(frozen=True)
class _ScanRead:
    body: bytes = b""
    too_large: bool = False
    compressed: bool = False
    cut: bool = False


async def _scan_read(request: _ApplicationRequest) -> _ScanRead:
    """A checked call's body, read no further than the opt-out scan limit, and why it cannot be
    scanned if it cannot."""
    too_large = suppression.declared_too_large(request.headers.get("content-length"))
    is_compressed = request.has_body and suppression.compressed(request.headers.get("content-encoding"))
    if not request.has_body or too_large or is_compressed:
        return _ScanRead(b"", too_large, is_compressed)
    read = await _read_scannable(request)
    return _ScanRead(read or b"", read is None, False, cut=read is None)


async def _check_suppression(request: _ApplicationRequest, ep: dict, read: _ScanRead,
                             upstream_url: str = "") -> None:
    """Refuse a checked call whose request cannot be scanned or names an opted-out person. What is
    read is what is sent: the caller's query and path and, given `upstream_url`, that URL's own
    query and path (a tool's base URL may hold part of the row's path or a query of its own)."""
    body = suppression.check_body(read.body, too_large=read.too_large, is_compressed=read.compressed,
                                  host_only=suppression.host_only(ep), cut=read.cut)
    query = suppression.query_pairs(request.query_params.multi_items(), request.raw_query or "")
    path = request.raw_rest
    if upstream_url:
        sent = urlsplit(upstream_url)
        query += suppression.query_pairs(parse_qsl(sent.query, keep_blank_values=True), sent.query)
        path = f"{path}/{sent.path}"
    if suppression.scans_off_loop(query, path, body):
        await request.db.commit()
    await suppression.check_request(ep, query, path, body, request.headers.get("content-type", ""))


async def _scannable_or_empty(request: _ApplicationRequest) -> bytes:
    """What resolution may read of a checked call's body: nothing once it is over the limit (the
    call is refused 413 before anything else)."""
    return (await _read_scannable(request)) or b""


def _origin(url: str) -> str:
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.netloc}" if parts.netloc else ""


def create_call_context(call_input: CallInput) -> CallContext:
    # The caller's tags, parsed ONCE and read by everything below — the budgets, the ledger, the
    # idempotency scope and the audit row. Before the idempotency block on purpose: a malformed bag
    # must not burn the caller's label on its way to a 422.
    meta = _parse_call_meta(call_input.options.meta, call_input.caller)
    # ONE id for this call, minted before anything can spend: it becomes the ledger's call_id on a
    # metered call, lands on the audit row, and goes back as X-Treg-Call-Id — so a builder can join
    # our records to theirs on a single value.
    call_ref = new_sponsored_call_id() if call_input.sponsored is not None else new_id()
    return CallContext(input=call_input, call_ref=call_ref, meta=meta)


def _funding_meta(request: _ApplicationRequest, mk: MarketplaceCall | None, *,
                  failure: CallFailure | None = None) -> dict[str, str] | None:
    """A sponsored call's funding and, on the root event, why it stopped."""
    sponsored = request.context.input.sponsored
    if sponsored is None:
        return None
    pool = (extension_policy.registry.sponsor_pool_for(mk.endpoint_id, source=sponsored.source, route=sponsored.route)
            if mk is not None else None)
    meta = {"funding": "sponsored", **({"key_slot": mk.key_slot} if mk is not None and mk.key_slot else {}),
            **({"sponsor_pool": pool.id} if pool is not None else {})}
    if sponsored.route:
        return {**meta, "route_id": sponsored.route}
    if failure and (failure.kind in routed.SPONSOR_REFUSALS or failure.kind == "sponsored_over_cap"):
        meta["free_stop"] = failure.kind
        if scope := failure.detail.get("limit_scope"):
            meta["free_limit_scope"] = scope
    elif (summary := request.context.route_summary) and summary.get("free_stop"):
        meta["free_stop"] = summary["free_stop"]
        if scope := summary.get("free_limit_scope"):
            meta["free_limit_scope"] = scope
    return meta


def _required_caller_org(caller) -> int:
    """Positive org of the authenticated caller, or refuse before a balance session.

    Skip-direct never reserves a parent, so that call's `payer_org_id` stays empty.
    Overflow cancellation has to name this caller. It must not copy the org onto the parent.
    """
    return money_admission.require_balance_orgs([caller.org_id])[0]


async def _finish_cancelled_call(
    request: _ApplicationRequest,
    mk: MarketplaceCall | None,
    call_ref: str,
    response: UpstreamResponse | None = None,
    *,
    trusted_org_id: int | None = None,
    sent: bool = False,
) -> None:
    claim, request.state.idem_claim = request.state.idem_claim, None
    if mk is not None and mk.metered:
        request.context.finalization = FinalizationState.FINALIZING
    await finish_cancelled_call(
        claim, mk, call_ref, response, trusted_org_id=trusted_org_id, sent=sent,
        dispatched=request.context.dispatched)


# Compensations that outlive a cancelled caller; referenced here until they finish.
_compensations: set[asyncio.Future] = set()


async def _compensate(*steps) -> None:
    """Run every step in one task of its own, so a cancellation of the caller while the first is
    in flight cannot skip the rest. The caller's cancellation still propagates."""
    task = asyncio.ensure_future(asyncio.gather(*steps, return_exceptions=True))
    _compensations.add(task)
    task.add_done_callback(_compensations.discard)
    await asyncio.shield(task)


async def _await_before_reserve(awaitable, request: _ApplicationRequest, call_ref: str):
    try:
        return await awaitable
    except asyncio.CancelledError:
        await _finish_cancelled_call(request, None, call_ref)
        raise


def _set_caller_max_cost(request, mk: MarketplaceCall) -> None:
    """Carry the caller's ceiling to the common reservation gate, including overflow."""
    if routed.free_only(request.context.input.options.route_option):
        mk.max_cost_micro = 0
        return
    raw = request.context.input.options.route_option(routed.MAX_COST_HEADER)
    if raw is None or not str(raw).strip():
        return
    try:
        mk.max_cost_micro = int(round(float(raw) * 1_000_000))
    except (ValueError, OverflowError) as exc:
        raise ResolutionFailed("catalog_parameter_invalid", status_code=400, rule="type",
                               detail=f"{routed.MAX_COST_HEADER} must be a USD number") from exc


def _provider_ceiling_micro(caller_micro: int) -> int:
    """Largest provider charge that still settles within the caller's ceiling.

    `with_margin` rounds up. At margin 0 the ceiling is already that charge.
    """
    if caller_micro <= 0 or get_settings().platform_margin <= 0:
        return caller_micro
    lo, hi = 0, caller_micro
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if with_margin(mid) <= caller_micro:
            lo = mid
        else:
            hi = mid - 1
    return lo


def _format_ceiling_usd(micro: int) -> str:
    """USD text for an upstream ceiling parameter: no exponent, no trailing zeros."""
    micro = int(micro)
    sign = "-" if micro < 0 else ""
    whole, frac = divmod(abs(micro), 1_000_000)
    if frac == 0:
        return f"{sign}{whole}"
    return f"{sign}{whole}.{frac:06d}".rstrip("0")


def _ceiling_rule(endpoint_id: str, provider: str | None) -> dict | None:
    """The `ceiling_param` rule of an endpoint: its row's, else its provider file's."""
    cat = catalog_store.load()
    ep = cat.by_id.get(endpoint_id) or {}
    rule = ep.get("ceiling_param")
    if not isinstance(rule, dict):
        rule = cat.ceiling_params.get(str(ep.get("provider") or provider or ""))
    name = rule.get("name") if isinstance(rule, dict) else None
    if (not isinstance(rule, dict) or rule.get("in") not in ("query", "body")
            or rule.get("unit") not in ("usd", "credit") or not isinstance(name, str) or not name):
        return None
    return rule


def _ceiling_text(rule: dict, *, caller_micro: int | None, held_micro: int | None = None,
                  credit_micro: int = 0) -> str | None:
    """The ceiling value to send, as a number in the rule's unit, or None for nothing.

    The caller's own ceiling when one was sent; on a rule that says `value: hold`, what the call
    holds (`held_micro`), lowered to the caller's ceiling when that is smaller. A credit amount is
    rounded down, so it never stands for more than the micro-USD it came from.
    """
    amounts = []
    if caller_micro is not None and caller_micro >= 0:
        amounts.append(_provider_ceiling_micro(caller_micro))
    if rule.get("value") == "hold" and held_micro is not None and held_micro > 0:
        amounts.append(held_micro)
    if not amounts:
        return None
    micro = min(amounts)
    if rule["unit"] == "usd":
        return _format_ceiling_usd(micro)
    if credit_micro <= 0:
        return None
    credits = (Decimal(micro) / Decimal(credit_micro)).quantize(Decimal("0.000001"), rounding=ROUND_DOWN)
    return format(credits.normalize(), "f")


def _call_ceiling(mk: MarketplaceCall | None, where: str) -> tuple[str, str] | None:
    """(name, value) of the ceiling this call sends in `where` (`query` or `body`), or None.

    The hold and the credit rate are treg's, so both apply on treg's key only."""
    if mk is None:
        return None
    rule = _ceiling_rule(mk.endpoint_id, mk.provider)
    if rule is None or rule["in"] != where:
        return None
    on_platform = getattr(mk, "tier", None) == "platform"
    text = _ceiling_text(
        rule, caller_micro=mk.max_cost_micro,
        held_micro=getattr(mk, "held_micro", None) if on_platform else None,
        credit_micro=getattr(mk, "reported_charge_unit_micro", 0) if on_platform else 0)
    return None if text is None else (rule["name"], text)


def _ceiling_query(mk: MarketplaceCall | None, query_items: tuple[tuple[str, str], ...]) -> tuple[tuple[str, str], ...]:
    """The catalog ceiling parameter to append, or nothing.

    A caller who already sent the parameter keeps their value. The pair is absent from the
    inbound query, so it does not enter params_hash or the archive key.
    """
    pair = _call_ceiling(mk, "query")
    if pair is None or any(key == pair[0] for key, _ in query_items):
        return ()
    return (pair,)


def ceiling_query(endpoint_id: str, provider: str | None, max_cost_micro: int | None,
                  query_items: tuple[tuple[str, str], ...]) -> tuple[tuple[str, str], ...]:
    """`_ceiling_query` for one endpoint and a caller's ceiling, without a resolved call."""
    rule = _ceiling_rule(endpoint_id, provider)
    if rule is None or rule["in"] != "query" or any(key == rule["name"] for key, _ in query_items):
        return ()
    text = _ceiling_text(rule, caller_micro=max_cost_micro)
    return () if text is None else ((rule["name"], text),)


def ceiling_body(body: bytes, name: str, value: str) -> bytes | None:
    """`body` with the top-level member `name: value` added, every other byte as the caller sent
    it; None when nothing is added: the body is not a JSON object, or it already has the member."""
    try:
        parsed = json.loads(body)
    except (ValueError, UnicodeDecodeError, RecursionError):
        return None
    if not isinstance(parsed, dict) or name in parsed:
        return None
    text = body.rstrip()
    member = json.dumps(name).encode() + b":" + value.encode()
    return text[:-1] + (b"," if parsed else b"") + member + b"}"


def _with_ceiling_body(upstream: UpstreamRequest, mk: MarketplaceCall | None, body: bytes,
                       body_read: bool) -> UpstreamRequest:
    """`upstream` carrying the row's body ceiling, or `upstream` itself. Only a body the call
    already read whole and that is sent as written (no Content-Encoding) can take it. The inbound
    request is untouched, so params_hash, the archive key and the idempotency claim never see it."""
    pair = _call_ceiling(mk, "body")
    if pair is None or not body_read or not body:
        return upstream
    if any(k.lower() == b"content-encoding" for k, _ in upstream.raw_headers):
        return upstream
    capped = ceiling_body(body, *pair)
    if capped is None:
        return upstream

    async def stream():
        yield capped

    async def read() -> bytes:
        return capped

    headers = tuple((k, v) for k, v in upstream.raw_headers
                    if k.lower() not in (b"content-length", b"transfer-encoding"))
    return dataclasses.replace(
        upstream, body_stream=stream, body_read=read,
        raw_headers=(*headers, (b"content-length", str(len(capped)).encode())))


def _client_name(request: _ApplicationRequest) -> str:
    return request.context.input.client.name


def _outcome(status_code: int, refused_by: str | None, *, answered: bool) -> str:
    """Who produced the status: treg before any upstream trip, treg with no upstream answer, or the vendor."""
    if refused_by is not None:
        return "treg_refused"
    if not answered:
        return "gateway_failed"
    return "ok" if status_code < 400 else "vendor_error"


def _child_refusal(props: dict, exc: CallFailure) -> dict:
    """A deferred direct-attempt event, restated as the overflow child's own reservation refusal
    the caller got instead. The direct attempt's audit row stays as it was."""
    refused = _refusal_kind(exc.status_code)
    return props | {"status_code": exc.status_code, "refused_by": refused,
                    "outcome": _outcome(exc.status_code, refused, answered=False),
                    "failure_kind": exc.log_kind or exc.kind}


_CHILD_FAILURE_STATUSES = frozenset({401, 402, 403, 418, 429})
# Refused before anything was spent, so the call slot `authorize_call` took is given back.
_MEMBER_SPEND_REFUSALS = frozenset({"member_spend_cap_reached", "member_spend_cap_unavailable"})


def _log_failed_child(*, org_id: int | None, call_ref: str, mk: MarketplaceCall, status: int,
                      reached_provider: bool, refused_by: str | None, upstream_ms: int | None,
                      duration_ms: int | None) -> None:
    """A child attempt has no root request line, so one the vendor failed gets a `call_child`
    line of its own. A failure before the request left (a refusal, an SSRF block, a failed
    injection) is treg's, not the vendor's, and is left out; a timeout after sending is kept."""
    parent_ref, step, _position = call_event_app.ref_parts(call_ref)
    if parent_ref is None or not reached_provider or refused_by is not None:
        return
    if status < 500 and status not in _CHILD_FAILURE_STATUSES:
        return
    org_traffic.child_attempt(org_id=org_id, call_ref=call_ref, parent_ref=parent_ref, step=step,
                              endpoint_id=mk.endpoint_id, provider=mk.provider,
                              credential_tier=mk.tier, status=status,
                              upstream_ms=upstream_ms, duration_ms=duration_ms)


def _tool_called_props(method: str, client: ClientInfo, *, tool_name: str, status_code: int,
                       call_ref: str, team: str | None, own_tool: bool | None, refused_by: str | None,
                       answered: bool = True, duration_ms: int | None = None,
                       cached: bool = False, smoothed: str | None = None,
                       hit: bool | None = None, response_bytes: int | None = None,
                       optout_seen: bool = False) -> dict:
    """The `tool_called` event, minus the provider block. No params, bodies or full URL: per-call
    detail stays in the DB, joined on `call_ref`. The UA is kept because relay forwards it verbatim,
    so it is what the vendor's edge saw. An MCP call also names its host.
    `optout_seen` flags a call to a tool that is not checked whose query or path names someone on
    the opt-out list; never who. `team`, `mcp_caller` and `session` join the call to the searches
    and gets before it (`application.discovery_events`)."""
    user_agent = client.user_agent
    flags = {"optout_seen": True} if optout_seen else {}
    return flags | {"tool_name": tool_name, "status_code": status_code, "client": client.name,
            "method": method, "own_tool": own_tool, "duration_ms": duration_ms,
            "call_ref": call_ref, "outcome": _outcome(status_code, refused_by, answered=answered),
            "refused_by": refused_by, "cached": cached, "smoothed": smoothed, "hit": hit,
            "response_bytes": response_bytes, "user_agent": user_agent[:100],
            "ua_family": _norm_client(user_agent),
            "client_version": client.version[:32] or None,
            "session": client.session[:64] or None, "team": team or None,
            "agent": client.agent[:32] or None} | mcp_host_of(client)


class _HeaderView:
    def __init__(self, raw: tuple[tuple[bytes, bytes], ...]) -> None:
        self.raw = raw

    def get(self, name: str, default=None):
        wanted = name.lower().encode("latin-1")
        if wanted.startswith(CONTROL_HEADER_PREFIX):
            raise LookupError(f"{name} is never relayed; read it from CallOptions or ClientInfo")
        for key, value in self.raw:
            if key.lower() == wanted:
                return value.decode("latin-1")
        return default


def _upstream_busy(detail: str, provider: str | None = None) -> GatewayFailed:
    return GatewayFailed("upstream_busy", status_code=503, retry_after_s=RETRY_AFTER_INFLIGHT_S, detail={
        "error": "upstream_busy", "provider": provider, "retry_after_s": RETRY_AFTER_INFLIGHT_S,
        "message": f"{detail}; not charged, try again in {RETRY_AFTER_INFLIGHT_S} s"})


def _gateway_request_failure(exc: httpx.RequestError) -> GatewayFailed:
    if isinstance(exc, httpx.PoolTimeout):
        return _upstream_busy("no upstream connection was free")
    kind = "read_timeout" if isinstance(exc, httpx.ReadTimeout) else "connect_failed"
    return GatewayFailed(
        kind, status_code=502,
        detail=f"upstream request failed: {str(exc) or type(exc).__name__}")


def _now_ms() -> int:
    """A monotonic millisecond stamp for measuring a call's duration."""
    return int(time.monotonic() * 1000)


def _has_body(raw_headers: tuple[tuple[bytes, bytes], ...]) -> bool:
    headers = httpx.Headers(raw_headers)
    content_length = headers.get("content-length")
    return bool(content_length is not None and content_length != "0") or (
        "chunked" in headers.get("transfer-encoding", "").lower())


SMOOTHING_RETRY_MAX_S = 5
"""The longest `retry-after` treg will honour with one re-send (plan §4.4, decided 2026-08-28)."""


def _idempotent_read(request: _ApplicationRequest) -> bool:
    """Only a body-less GET/HEAD is re-sent: the same bytes, provably, with nothing to replay."""
    return request.method.upper() in ("GET", "HEAD") and not request.has_body


def _rate_refuses(mk: MarketplaceCall, seen: rate_observe.Seen | None) -> bool:
    """A capacity probe must reach the vendor, and a team's poll of its own submitted job is not a
    new call: both are counted in the window, never refused by it."""
    return (seen is not None and seen.refuses and mk.probe_lock_id is None
            and not mk.free_owned_poll)


def _provider_rate_limited(mk: MarketplaceCall, seen: rate_observe.Seen) -> GatewayFailed:
    return GatewayFailed("provider_rate_limited", status_code=429, detail={
        "error": "provider_rate_limited", "provider": mk.provider, "endpoint_id": mk.endpoint_id,
        "retry_after_s": seen.retry_after_s,
        "message": f"treg's account for {mk.provider} is at its rate limit; nothing was sent or "
                   f"charged, try again in {seen.retry_after_s} s"},
        retry_after_s=seen.retry_after_s)


def _burst_retry_after(provider: str, response: UpstreamResponse, body: bytes) -> float | None:
    """Seconds to wait before ONE re-send, or None when this 429 must be relayed as is: a quota
    429 (exhausted — marked after the settle), an unknown one, or a burst longer than the cap."""
    signal = capacity_signatures.classify(provider, 429, httpx.Headers(response.raw_headers), body[:4096])
    if signal is None or signal.kind != "burst" or signal.retry_after_s is None:
        return None
    if signal.retry_after_s > SMOOTHING_RETRY_MAX_S:
        return None
    return float(signal.retry_after_s)


def _account_out_2xx(mk: MarketplaceCall, response: UpstreamResponse, body: bytes) -> bool:
    """A vendor that says "out of credits" inside a 2xx (Icypeas) is OUR account failing, not a
    served answer: never archived, released by the settle, and treated by the breaker, the error
    evidence and overflow as the error it is."""
    return (mk.tier == "platform" and 200 <= response.status < 300
            and capacity_signatures.is_exhausting(capacity_signatures.classify(
                mk.provider, response.status, httpx.Headers(response.raw_headers), body[:4096])))


def _refusal_kind(status_code: int) -> str | None:
    if status_code >= 500:
        return None
    return {401: "auth", 402: "balance", 403: "policy", 404: "resolution", 410: "retired",
            429: "cap", 451: "opted_out"}.get(status_code, "request")


async def _empty_body():
    if False:
        yield b""


async def _one_chunk(body: bytes):
    yield body


async def _closed() -> None:
    return None


async def _drain(response: UpstreamResponse) -> bytes:
    """Read a small buffered response and re-arm it so it can still be returned."""
    chunks = []
    async for chunk in response.body_stream:
        chunks.append(chunk)
    body = b"".join(chunks)
    response.body_stream = _one_chunk(body)
    return body


def _with_body(response: UpstreamResponse, body: bytes) -> UpstreamResponse:
    """`response` carrying `body` instead, identity-encoded, with its own Content-Length."""
    headers = tuple((k, v) for k, v in response.raw_headers
                    if k.lower() not in (b"content-length", b"content-encoding"))
    return UpstreamResponse(response.status, headers + ((b"content-length", str(len(body)).encode()),),
                            _one_chunk(body), response.close, truncated=response.truncated)


KEEP_REPORTED_CHARGE_HEADER = "x-treg-keep-reported-charge"


def answer_for_caller(endpoint_id: str | None, body: bytes, keep_reported_charge: str | None) -> bytes:
    """A metered 2xx answer as the caller receives it: with `strip_reported_charge` on, without the
    member its row's settlement reads the provider's own charge from, unless the request sends
    `X-Treg-Keep-Reported-Charge`; the members a row's `provider_cost` names are removed whatever
    the switch and the header say. `body` itself when nothing is removed."""
    endpoint = catalog_store.load().by_id.get(endpoint_id or "")
    body = reported_charge.without_private(endpoint, body)
    if not get_settings().strip_reported_charge:
        return body
    if (keep_reported_charge or "").strip().lower() in ("1", "true", "yes", "on"):
        return body
    return reported_charge.without(reported_charge.path_of(endpoint), body)


def stored_answer_for_caller(provider: str | None, endpoint_id: str | None, body: bytes,
                             keep_reported_charge: str | None, *, metered: bool) -> bytes:
    """An archived answer as `GET /calls/{id}/result` shows it: treg's own credentials for the
    provider masked (`evidence.platform_answer_mask`, which also covers a copy kept before the
    archive masked them), then `answer_for_caller` for a metered 2xx."""
    body = platform_answer_mask(provider).answer(body)
    return answer_for_caller(endpoint_id, body, keep_reported_charge) if metered else body


def _without_private_error(
    mk: MarketplaceCall, response: UpstreamResponse, body: bytes,
) -> tuple[UpstreamResponse, bytes]:
    """Drop private account fields before recording error evidence or relaying a shared-key error."""
    endpoint = catalog_store.load().by_id.get(mk.endpoint_id or "")
    if not endpoint or not endpoint.get("provider_cost"):
        return response, body
    identity = _decompress_for_scan(body, _response_header(response, "content-encoding") or "")
    if identity is None:
        return response, body
    public = reported_charge.without_private(endpoint, identity)
    return (response, body) if public is identity else (_with_body(response, public), public)


def _without_reported_charge(
    request: _ApplicationRequest, mk: MarketplaceCall, response: UpstreamResponse, body: bytes,
) -> tuple[UpstreamResponse, bytes]:
    """The response carrying `answer_for_caller`'s bytes. Settlement, outcome and the archive have
    already read the provider's own."""
    if not 200 <= response.status < 300 or not _identity_encoded(response):
        return response, body
    served = answer_for_caller(mk.endpoint_id, body, request.context.input.options.keep_reported_charge)
    return (response, body) if served is body else (_with_body(response, served), served)


def _own_key_credit_answer(mk, response: UpstreamResponse, body: bytes) -> tuple[bool, str]:
    """(out of credit, the answer as the caller received it): a provider's error on the team's
    own key, read by the capacity signature table. A 401 is the key itself, never credit."""
    if response.status < 400 or response.status == 401:
        return False, ""
    identity = _decompress_for_scan(body, _response_header(response, "content-encoding") or "")
    text = identity[:_ERROR_BODY_SLICE].decode("utf-8", "replace") if identity else ""
    signal = capacity_signatures.classify(
        mk.provider, response.status, httpx.Headers(response.raw_headers), text[:4096])
    return signal is not None and signal.kind == "balance", text


OWN_KEY_FALLBACK_STATUSES = frozenset({401, 402, 403, 429})


def _own_key_account_out(mk, response: UpstreamResponse, body: bytes) -> bool:
    """An own-key error the capacity signature table reads as the team's account out of money or
    out of its period allowance, whatever its status."""
    if mk is None or response.status < 400:
        return False
    identity = _decompress_for_scan(body, _response_header(response, "content-encoding") or "")
    text = identity[:_ERROR_BODY_SLICE].decode("utf-8", "replace") if identity else ""
    signal = capacity_signatures.classify(
        mk.provider, response.status, httpx.Headers(response.raw_headers), text[:4096])
    return signal is not None and signal.kind in ("balance", "quota")


def _own_key_fallback_due(request: _ApplicationRequest, mk, status: int, body_kept: bool, *,
                          account_out: bool) -> bool:
    """Whether a root catalog call its team's own key failed is sent once more on treg's key
    (proxy-model.md "Own-key fallback"): a rejected, out-of-credit or rate-limited key, on a
    re-sendable request, for a team that has not turned it off."""
    call_input = request.context.input
    return (get_settings().own_key_fallback
            and mk is not None and mk.tier in ("tool", "credential") and not mk.metered
            and not mk.async_descriptor and not mk.spooled_evidence
            and not call_input.routed_child and call_input.child_of is None
            and not call_input.own_key_fallback and ":" not in request.context.call_ref
            and not getattr(request.caller.org, "own_key_fallback_disabled", False)
            and request.method.upper() in overflow_cycle.OVERFLOW_METHODS
            and (body_kept or not request.has_body)
            and (status in OWN_KEY_FALLBACK_STATUSES or account_out)
            and own_key_fallback_offered(mk.endpoint_id, request.caller.org))


async def _own_key_fallback(request: _ApplicationRequest, mk, own_status: int, caller_body: bytes,
                            upstream_client: httpx.AsyncClient, idem_key,
                            own_response: UpstreamResponse | None = None) -> UpstreamResponse | None:
    """Send the call once more on treg's key as a child (`{call_ref}:fallback`, its own audit row,
    hold and charge) and return its answer unaltered, or None to keep the own key's answer: the
    child could not be resolved or refused before sending, or answered an error it did not bill."""
    parent = request.context
    await request.db.close()   # the child opens its own sessions; none is held while it is upstream
    idem_header = IDEMPOTENCY_HEADER.lower().encode()
    items = tuple(request.query_params.items)
    child = CallContext(
        input=dataclasses.replace(
            parent.input, raw_rest=mk.endpoint_id, catalog_only=True, own_key_fallback=True,
            raw_headers=tuple((k, v) for k, v in parent.input.raw_headers
                              if k.lower() != idem_header),
            options=dataclasses.replace(parent.input.options, idempotency_key=None),
            query_items=items, raw_query=urlencode(items), body=routed._Bytes(caller_body)),
        call_ref=f"{parent.call_ref}:fallback", meta=parent.meta)
    response: UpstreamResponse | None = None

    async def _cancelled() -> None:
        if own_response is not None:
            await own_response.close()
        if child.allowance_charged or child.finalization in (
                FinalizationState.FINALIZING, FinalizationState.FINALIZED):
            # The child's charge may stand: keep the claim pending for the stale check to resolve,
            # as a routed parent does, so a retry with the same key cannot pay twice.
            request.state.idem_claim = None
        await _finish_cancelled_call(request, None, parent.call_ref, response)

    try:
        response = await execute_call(child, upstream_client)
    except CallFailure:
        return None
    except asyncio.CancelledError:
        await _cancelled()
        raise
    except Exception:  # the own key's answer stands; the child logged its own failure
        logging.getLogger("treg.proxy").warning(
            "own-key fallback for %s failed", parent.call_ref, exc_info=True)
        return None
    try:
        charged = int(_response_header(response, "x-treg-cost-micro") or 0)
    except ValueError:
        charged = 0
    if response.status >= 400 and not charged:
        await response.close()
        return None
    request.state.call_cost_micro = charged
    parent.result_error = child.result_error
    if idem_key:
        # A free answer the child streamed (a large utility list) is not buffered here either:
        # the replay keeps a body-free receipt, as on the direct path.
        try:
            length = int(_response_header(response, "content-length") or -1)
        except ValueError:
            length = -1
        buffered = charged > 0 or 0 <= length <= _ERROR_SCAN_MAX
        try:
            await _store_idempotent(idem_key, request.caller, status_code=response.status,
                                    body=await _drain(response) if buffered else b"",
                                    media_type=_response_header(response, "content-type"),
                                    charged_micro=charged, metered=buffered,
                                    call_ref=parent.call_ref,
                                    response_retention_forbidden=_response_retention_forbidden(
                                        mk.endpoint_id),
                                    free_failure=_settled_free_failure(
                                        child, _response_header(response, "x-treg-upstream-failed"),
                                        charged))
        except asyncio.CancelledError:
            await _cancelled()
            raise
        request.state.idem_claim = None
    served_via = _response_header(response, "x-treg-served-via")
    _set_response_header(response, "X-Treg-Cost-Micro", str(charged))
    _set_response_header(response, "X-Treg-Call-Id", parent.call_ref)
    _set_response_header(response, "X-Treg-Fallback-Call-Id", child.call_ref)
    _set_response_header(response, "X-Treg-Served-Via",
                         f"own-key-fallback, {served_via}" if served_via else "own-key-fallback")
    _set_response_header(response, "X-Treg-Own-Key-Status", str(own_status))
    return response


def _redact_error_body(
    response: UpstreamResponse, body: bytes, tool, secrets: dict,
) -> tuple[UpstreamResponse, bytes]:
    """Mask injected credentials out of a WHOLE error body before the caller receives it.

    Providers echo the request back in errors (TikHub's 402 "Insufficient balance" returns every
    request header, Authorization included). Unchanged bodies keep their original bytes and
    encoding; a redacted one is re-sent identity-encoded.
    """
    encoding = next((v.decode("latin-1") for k, v in response.raw_headers
                     if k.lower() == b"content-encoding"), "")
    redacted, was_redacted = redact_error_response(
        body, tool, secrets, content_encoding=encoding)
    if not was_redacted:
        return response, body
    return _with_body(response, redacted), redacted


def _mask_answer(
    response: UpstreamResponse, body: bytes, masks: AnswerMask,
) -> tuple[UpstreamResponse, bytes]:
    """`response` carrying `body` with injected credentials masked (`evidence.AnswerMask`); both
    unchanged, bytes and encoding, when the answer quotes none."""
    masked = masks.answer(body, _response_header(response, "content-encoding"))
    if masked is body:
        return response, body
    return _with_body(response, masked), masked


async def _without_issued_tokens(response: UpstreamResponse, shape: str) -> UpstreamResponse:
    """`response` without the access tokens the platform wrote into it. One that cannot be read
    whole fails the call: never relayed unread."""
    response, whole = await _read_whole_if_small(response, _ERROR_SCAN_MAX)
    hidden = None if whole is None else hide_issued_tokens(
        whole, shape, content_encoding=_response_header(response, "content-encoding") or "")
    if hidden is None:
        await response.close()
        raise GatewayFailed(
            "response_buffer_limit", status_code=502,
            detail="the provider's answer is too large or cannot be read; ask for fewer fields or rows")
    return response if hidden is whole else _with_body(response, hidden)


async def _verify_public_managed_resources(
    mk: MarketplaceCall, secrets: dict, upstream_client: httpx.AsyncClient,
) -> None:
    """Authorize shared-key public resources without exposing another org's private ids."""
    lookup = (mk.managed_resource or {}).get("public_lookup") or {}
    if not mk.public_resource_ids or not lookup:
        return
    for upstream_id in mk.public_resource_ids:
        path = str(lookup["path"]).replace("{id}", quote(upstream_id, safe=""))
        upstream_url = f"{mk.tool.base_url.rstrip('/')}{path}"
        try:
            response = await relay(
                UpstreamRequest(
                    method="GET", raw_headers=(), query_items=(),
                    body_stream=_empty_body, has_body=False,
                ),
                upstream_url,
                mk.tool,
                secrets,
                upstream_client,
                force_identity=True,
            )
            chunks: list[bytes] = []
            size = 0
            try:
                async for chunk in response.body_stream:
                    size += len(chunk)
                    if size > 256 * 1024:
                        raise ValueError("public resource response too large")
                    chunks.append(chunk)
            finally:
                await response.close()
        except (httpx.RequestError, ValueError) as exc:
            raise GatewayFailed(
                "upstream_failed", status_code=502,
                detail="provider public-resource verification failed",
            ) from exc
        if response.status not in (200, 403, 404):
            raise GatewayFailed(
                "upstream_failed", status_code=502,
                detail="provider public-resource verification failed",
            )
        try:
            document = json.loads(b"".join(chunks)) if response.status == 200 else None
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise GatewayFailed(
                "upstream_failed", status_code=502,
                detail="provider public-resource verification failed",
            ) from exc
        required = lookup.get("requires") or {}
        if (not isinstance(document, dict)
                or any(_document_value(document, key) != value
                       for key, value in required.items())):
            raise AuthorizationFailed(
                "provider_resource_not_owned", status_code=403,
                detail={"error": "provider_resource_not_owned",
                        "message": "resource is not owned by this organization"},
            )


def _bytes_response(
    content: bytes, status_code: int = 200, media_type: str = "",
    headers: dict[str, str] | None = None,
) -> UpstreamResponse:
    raw = [(b"content-length", str(len(content)).encode())]
    if media_type:
        raw.append((b"content-type", media_type.encode("latin-1")))
    raw.extend((name.lower().encode("latin-1"), value.encode("latin-1"))
               for name, value in (headers or {}).items())
    return UpstreamResponse(status_code, tuple(raw), _one_chunk(content), _closed)


async def _compensate_managed_create(
    mk: MarketplaceCall, upstream_id: str, org_id: int, secrets: dict, upstream_client,
) -> bool:
    """Best-effort delete after the provider accepted a create treg could not assign."""
    cleanup_id = str((mk.managed_resource or {}).get("cleanup_endpoint") or "")
    catalog = catalog_store.load()
    cleanup = catalog.by_id.get(cleanup_id)
    provider = oauth_providers.get(mk.provider)
    if not cleanup or provider is None:
        return False
    url = provider.base_url.rstrip("/") + "/" + str(cleanup["path"]).lstrip("/")
    url = url.replace("{id}", quote(upstream_id, safe=""))
    raw_headers = tag_shared_client(
        (), catalog.client_headers.get(mk.provider), mk.provider, org_id,
    ) if mk.tier == "platform" else ()
    request = UpstreamRequest(
        method="DELETE", raw_headers=raw_headers, query_items=(), body_stream=_empty_body,
        has_body=False,
    )
    try:
        response = await relay(request, url, mk.tool, secrets, upstream_client, force_identity=True)
        await _drain(response)
        await response.close()
        return response.status in (200, 202, 204, 404)
    except Exception:  # noqa: BLE001 - original persistence failure remains authoritative
        return False


async def _apply_managed_resource_result(
    mk: MarketplaceCall, *, caller, call_ref: str, status: int, response_body: bytes,
    request_body: bytes, request_headers, query: QueryValues, secrets: dict, upstream_client,
) -> None:
    """Commit shared-account lifecycle state only after the provider has answered."""
    rule = mk.managed_resource or {}
    operation = rule.get("operation")
    if not operation:
        return
    successful = 200 <= status < 300
    endpoint = _catalog_endpoint_for(mk.endpoint_id) or {"id": mk.endpoint_id}
    if operation == "create":
        if not successful:
            return
        try:
            document = json.loads(response_body)
            upstream_id = _document_value(
                document, str((rule.get("id") or {}).get("path") or ""))
        except (ValueError, UnicodeDecodeError):
            upstream_id = None
        if not isinstance(upstream_id, str) or not upstream_id.strip():
            raise GatewayFailed(
                "provider_resource_state_failed", status_code=502,
                detail="provider created a resource without returning its id",
            )
        upstream_id = upstream_id.strip()
        name_rule = rule.get("name_from") or {}
        display_name = ""
        if name_rule:
            source = (document if name_rule.get("in") == "response"
                      else _request_body_document(endpoint, request_body, request_headers))
            found = _document_value(source, str(name_rule.get("path") or ""))
            display_name = found if isinstance(found, str) else ""
        try:
            async with session_maker() as resource_db:
                await provider_resources.register(
                    resource_db, org_id=caller.org_id, provider=mk.provider,
                    resource_kind=str(rule.get("kind") or ""), upstream_id=upstream_id,
                    display_name=display_name, created_by=caller.email,
                    source_call_id=call_ref, key_slot=mk.key_slot,
                    facts=resource_facts.read(
                        mk.provider, str(rule.get("kind") or ""), upstream_id, document),
                )
                await resource_db.commit()
        except provider_resources.ResourceCollision as exc:
            logging.getLogger("treg.provider_resources").error(
                "PLATFORM RESOURCE COLLISION: %s %s already belongs to another org",
                mk.provider, upstream_id,
            )
            raise GatewayFailed(
                "provider_resource_state_failed", status_code=502,
                detail="provider resource ownership could not be established",
            ) from exc
        except Exception as exc:
            cleaned = await _compensate_managed_create(
                mk, upstream_id, caller.org_id, secrets, upstream_client)
            logging.getLogger("treg.provider_resources").error(
                "PLATFORM RESOURCE NOT RECORDED: %s %s; compensation_deleted=%s",
                mk.provider, upstream_id, cleaned, exc_info=True,
            )
            raise GatewayFailed(
                "provider_resource_state_failed", status_code=502,
                detail="provider resource could not be recorded; the platform attempted cleanup",
            ) from exc
        return

    if not successful and not (operation == "delete" and status == 404):
        return
    ids = _managed_values(endpoint, rule, query, request_body, request_headers)
    public_ids = set(mk.public_resource_ids)
    kind = str(rule.get("kind") or "")
    # Only an answer about the resource itself is read for facts, never one that relays its content.
    answered = None
    if operation in ("read", "update") and resource_facts.reads(mk.provider, kind):
        try:
            answered = json.loads(response_body)
        except (ValueError, UnicodeDecodeError, RecursionError):
            answered = None
    try:
        async with session_maker() as resource_db:
            for upstream_id in ids:
                # Public ids were verified against the provider before the main call and have no
                # local lifecycle row to update. Owned ids retain the post-call consistency check.
                if operation == "use" and upstream_id in public_ids:
                    continue
                row = await provider_resources.owned(
                    resource_db, caller.org_id, mk.provider, str(rule.get("kind") or ""),
                    upstream_id, include_deleted=operation == "delete",
                )
                if row is None:
                    raise RuntimeError("authorized provider resource disappeared")
                if operation == "delete":
                    provider_resources.tombstone(row)
                elif operation == "update":
                    name_rule = rule.get("name_from") or {}
                    if name_rule:
                        document = _request_body_document(endpoint, request_body, request_headers)
                        name = _document_value(document, str(name_rule.get("path") or ""))
                        if isinstance(name, str) and name.strip():
                            provider_resources.rename(row, name)
                facts = (resource_facts.read(mk.provider, kind, upstream_id, answered)
                         if answered is not None else None)
                if facts is not None:
                    provider_resources.learn(row, facts, paid_by=call_ref if operation == "update" else "")
            await resource_db.commit()
    except Exception as exc:
        raise GatewayFailed(
            "provider_resource_state_failed", status_code=502,
            detail="provider resource state could not be updated; retry the request",
        ) from exc


def _response_header(response: UpstreamResponse, name: str, default: str = "") -> str:
    wanted = name.encode("latin-1")
    for key, value in reversed(response.raw_headers):
        if key.lower() == wanted:
            return value.decode("latin-1")
    return default


def _set_response_header(response: UpstreamResponse, name: str, value: str | None) -> None:
    wanted = name.lower().encode("latin-1")
    response.raw_headers = tuple(
        (key, old) for key, old in response.raw_headers if key.lower() != wanted
    )
    if value is not None:
        response.raw_headers += ((wanted, value.encode("latin-1")),)


def _note_review_refusal(response: UpstreamResponse, secrets: dict, body: bytes,
                         charged: int, endpoint_id: str | None) -> None:
    """Name the review-pending scopes behind a provider's "the app lacks this permission" error.

    The body stays the provider's; the two headers tell the caller the grant is not at fault."""
    if response.status < 400:
        return
    candidates = [
        (provider, secret) for secret in secrets.values()
        if (provider := oauth_providers.get(secret.provider) if secret.provider else None)
        and provider.review_scopes and provider.review_refusal[0]
    ]
    if not candidates:
        return
    identity = _decompress_for_scan(body, _response_header(response, "content-encoding"))
    try:
        parsed = json.loads(identity) if identity else None
    except (ValueError, RecursionError):
        return
    entry = catalog_store.load().by_id.get(endpoint_id or "")
    for provider, secret in candidates:
        scopes = oauth_providers.review_refusal_scopes(
            provider, (secret.granted_scopes or "").split(), parsed,
            entry, secret.authorization_method or "")
        if scopes:
            note = oauth_providers.review_refusal_note(provider, scopes)
            if not charged:
                note += " This call was not charged."
            _set_response_header(response, "X-Treg-Review-Pending", " ".join(scopes))
            _set_response_header(response, "X-Treg-Review-Pending-Text", note)
            return


def _quota_targets(request: _ApplicationRequest, endpoint_id: str) -> tuple[tuple[int, str], ...]:
    if not get_settings().org_endpoint_quota_enabled:
        return ()
    target = (request.caller.org_id, endpoint_id)
    return tuple(dict.fromkeys(
        candidate for candidate in (*request.context.quota_pending, target)
        if candidate not in request.context.quota_admissions))


_quota_warning_at: float | None = None


def _warn_quota_unavailable() -> None:
    global _quota_warning_at
    now = time.monotonic()
    if _quota_warning_at is None or now - _quota_warning_at >= 60:
        _quota_warning_at = now
        logging.getLogger("treg.org_endpoint_quota").warning(
            "Temporary endpoint quota state unavailable; allowing logical call")


async def _admit_org_endpoint(request: _ApplicationRequest, endpoint_id: str) -> None:
    targets = _quota_targets(request, endpoint_id)
    if not targets:
        return
    if request.db.in_transaction():
        await request.db.commit()
    if len(targets) == 1:
        outcome, failed_target = await org_endpoint_quota.admit(*targets[0]), targets[0]
    else:
        outcome, failed_target = await org_endpoint_quota.admit_many(targets)
    if outcome in {"allowed", "unavailable"}:
        if outcome == "unavailable":
            _warn_quota_unavailable()
            try:
                analytics.capture_quota_fail_open(targets)
            except Exception:  # noqa: BLE001 - observation cannot block a permitted call
                pass
        request.context.quota_admissions.update(targets)
        return
    request.state.call_cost_micro = 0
    kind = "org_endpoint_quota_exceeded"
    request.context.refused_by = "policy"
    raise AuthorizationFailed(kind, status_code=429, detail={
        "error": kind, "endpoint_id": (failed_target or targets[0])[1],
        "message": "The organization's allowance for this endpoint is exhausted.",
    })


def answer_copy_forbidden(ep: dict | None) -> bool:
    """Catalog restrictions apply both when saving a copy and when looking it up again."""
    if not ep:
        return False
    cache = ep.get("cache")
    return bool(ep.get("people_data") or ep.get("storage_forbidden") or ep.get("platform_auth") == "anonymous"
                or ep.get("response_retention") == "forbidden"
                or (isinstance(cache, dict) and cache.get("mode") == "forbidden")
                or (cache == "forbidden" and ep.get("platform") not in catalog_store.GENERATED_MEDIA_PLATFORMS))


def _keeps_answer(ep: dict | None, *, tier: str, status: int, charged: int, size: int,
                  content_type: str, client_name: str, keyed: bool, opted_out: bool,
                  end_user: bool, end_user_connection: bool, sponsored: bool, failed: bool) -> bool:
    """A caller's expiring copy has no cache sharing or cache admission path."""
    settings = get_settings()
    if (settings.answer_copy_ttl_s <= 0 or not ep or tier != "platform"
            or not 200 <= status < 300 or status == 206 or not 0 < size <= media_app.ANSWER_MAX_BYTES
            or failed or opted_out or end_user or end_user_connection or sponsored or answer_copy_forbidden(ep)
            or (ep.get("provider") or "").lower() in settings.no_cache_providers_set):
        return False
    generated = ep.get("platform") in catalog_store.GENERATED_MEDIA_PLATFORMS
    if ep.get("spooled_response"):
        return charged > 0
    if charged > 0 and generated and not ep.get("async"):
        return True
    mime = content_type.partition(";")[0].strip().lower()
    large = size > settings.archive_max_body_bytes
    if mime.startswith(("audio/", "video/", "image/")) or mime in {"application/pdf", "application/octet-stream"}:
        return client_name == "mcp" or large
    text = mime.startswith("text/") or mime == "application/json" or mime.endswith("+json")
    return text and large and (client_name == "mcp" or keyed)


async def _offer_answer_copy(context: CallContext, mk: MarketplaceCall, response: UpstreamResponse,
                             body: bytes, size: int, *, charged: int, keyed: bool,
                             end_user_connection: bool, streaming: bool, failed: bool) -> bool:
    """Start a private recovery copy and return whether it matches the delivered bytes for replay."""
    context.streaming_free_result = streaming
    ttl = get_settings().answer_copy_ttl_s
    if ttl <= 0 or getattr(mk, "team_account", "") or response.truncated or not _identity_encoded(response):
        return False
    ep = _catalog_endpoint_for(mk.endpoint_id)
    ctype = _response_header(response, "content-type")
    if streaming and context.input.client.name == "mcp" and not ctype:
        ctype = "application/octet-stream"
    caller = context.input.caller

    def eligible(length, mime=ctype):
        return _keeps_answer(
            ep, tier=mk.tier, status=response.status, charged=charged, size=length,
            content_type=mime, client_name=context.input.client.name, keyed=keyed,
            opted_out=caller.org.archive_opt_out_at is not None, end_user=context.input.options.end_user is not None,
            end_user_connection=end_user_connection, sponsored=context.input.sponsored is not None, failed=failed)

    def keep(spool):
        length = spool.claimed if streaming else size
        if not eligible(length):
            return False
        mask = platform_answer_mask(mk.provider)
        if spool is None:
            copy_body = mask.answer(body) if mask else body
            context.answer_copy = media_app.start_answer_copy(
                org_id=caller.org_id, call_id=context.call_ref, content_type=ctype,
                size=len(copy_body), body=copy_body, ttl_s=ttl)
            return context.answer_copy is not None and copy_body is body
        context.answer_copy = media_app.start_answer_copy(
            org_id=caller.org_id, call_id=context.call_ref, content_type=ctype, size=length,
            body=None if mask else spool.chunks(),
            open_body=(lambda: _mask_spool(spool, mask, media_app.ANSWER_MAX_BYTES)) if mask else None,
            release=spool.acquire(), ttl_s=ttl)
        return context.answer_copy is not None

    if streaming:
        declared = _response_header(response, "content-length")
        if eligible(int(declared) if declared.isascii() and declared.isdigit() and len(declared) <= 20
                    else media_app.ANSWER_MAX_BYTES):
            _copy_stream(response, media_app.ANSWER_MAX_BYTES, keep)
        return False
    if context.input.client.name == "mcp":
        context.answer_files_allowed = eligible(size, "application/octet-stream")
    spool = response.spool
    if spool is not None and keyed:
        if not eligible(size):
            return False
        mask = platform_answer_mask(mk.provider)
        if not mask:
            return keep(spool)
        rel = spool.acquire()
        try:
            upload_size, upload_body, masked_rel = await _mask_spool(spool, mask, media_app.ANSWER_MAX_BYTES)
        except Exception as exc:  # noqa: BLE001 - best effort, never fail the paid call
            rel()
            logging.getLogger("treg.media").warning("answer copy failed reason=%s", type(exc).__name__)
            return False
        except BaseException:
            rel()
            raise
        if masked_rel is not None:
            rel()
            rel = masked_rel
        context.answer_copy = media_app.start_answer_copy(
            org_id=caller.org_id, call_id=context.call_ref, content_type=ctype,
            size=upload_size, body=upload_body, release=rel, ttl_s=ttl)
        return context.answer_copy is not None and upload_size == size
    return keep(spool)


async def _execute_call(request: _ApplicationRequest, upstream_client: httpx.AsyncClient) -> UpstreamResponse:
    caller = request.caller
    refuse_on_gateway(caller.org)
    rest = request.raw_rest
    meta = request.context.meta
    call_ref = request.context.call_ref
    db = request.db
    options = request.context.input.options
    end_user_ref = options.end_user
    sponsored = request.context.input.sponsored
    entry = controls.entry_of(request.context.input)
    sponsored_ep = (sponsored_call.sponsored_endpoint(
        rest, caller, sponsored, tags=bool(meta.tags), end_user=end_user_ref is not None)
                    if sponsored is not None else None)
    end_user = None
    if end_user_ref is not None:
        end_user = await resolve_end_user(end_user_ref.strip(), caller)
        meta = request.context.meta = for_end_user(meta, end_user.id, end_user.daily_cap_micro)
    read_body = request.body
    intake_ep = (_intake_endpoint(rest, request)
                 if suppression.enabled() and request.has_body and options.idempotency_key
                 else None)
    if suppression.watches(intake_ep) and not suppression.host_only(intake_ep):
        async def read_body() -> bytes:
            read = await _scan_read(request)
            suppression.check_body(read.body, too_large=read.too_large, is_compressed=read.compressed)
            return read.body
    try:
        intake = await prepare_call_intake(
            meta=meta, call_input=request.context.input,
            # A sponsored call is never replayed: a retry is a second call, counted again.
            idempotency_header=None if sponsored is not None else options.idempotency_key,
            method=request.method,
            rest=rest,
            raw_query=request.raw_query or "",
            read_body=read_body,
            caller=caller,
            enforce_tag_budgets=_enforce_tag_budgets,
            call_ref=call_ref,
            surface=request.context.input.surface,
            end_user=str(end_user[0]) if end_user else "",
            # The route variant, as the router reads it; the suffix is already off `rest`.
            variant=(options.route_option(call_variant.ROUTE_HEADER) or "").strip().lower() or None,
        )
    except CallFailure:
        raise
    if intake.meta is not None and intake.meta is not meta:
        meta = request.context.meta = intake.meta
    idem_key = intake.idempotency_key
    if intake.replay is not None:
        replayed = intake.replay
        request.context.replay_of = replayed.call_ref or None
        replay_ep = (_replay_endpoint(rest, request)
                     if suppression.enabled() or replayed.answer_copy or replayed.status_code >= 400
                     else None)
        if suppression.watches(replay_ep):
            await _check_suppression(request, replay_ep, await _scan_read(request))
        stream = None
        if replayed.answer_copy:
            if (end_user_ref is None and caller.org.archive_opt_out_at is None
                    and not answer_copy_forbidden(replay_ep)):
                stream = await open_answer_replay(replayed, caller.org_id)
            if stream is None:
                replayed = lost_replay(replayed, idem_key)
        replay_body, removed = replayed.body, 0
        if suppression_answer.enforcing(replay_ep) and 200 <= replayed.status_code < 300 and replay_body:
            # The list changes: a stored answer is checked again each time it is served.
            await request.db.commit()
            checked = await suppression_answer.check_answer(
                replay_ep, replay_body, content_type=replayed.media_type or "", content_encoding="",
                own_key=False)
            replay_body = checked.body
            removed = checked.removed + await suppression_answer.removed_before(replayed.call_ref)
        treg_error = (replayed.status_code >= 400
                      and (is_idempotency_receipt(replayed.status_code, replay_body)
                           or replay_ep is None or replay_ep.get("kind") == "routed"))
        replay_response = _bytes_response(
            replay_body,
            status_code=replayed.status_code,
            media_type=replayed.media_type,
            headers={"X-Treg-Idempotent-Replay": "true",
                     **({suppression_answer.HEADER: str(removed)} if removed else {}),
                     # A replay charges nothing; the first call's charge is echoed separately so a
                     # client summing X-Treg-Cost-Micro never counts one call twice.
                     "X-Treg-Cost-Micro": "0",
                     # Omitted for a stale claim closed as `idempotency_outcome_unknown` (a
                     # stored 410 with no charge found): its original cost is not known.
                     **({} if replayed.status_code == 410 and not replayed.charged_micro
                        else {"X-Treg-Original-Cost-Micro": str(replayed.charged_micro)}),
                     # Only treg's own receipts and terminal routed/hub failures carry X-Treg-Error;
                     # a replayed billed provider 4xx stays attributed to the provider.
                     **({"X-Treg-Error": "1"} if treg_error else {}),
                     # The order that ran the first time, not what the rules say now.
                     **({"X-Treg-Route-Variant": replayed.route_variant} if replayed.route_variant else {}),
                     **({"X-Treg-Call-Id": replayed.call_ref} if replayed.call_ref else {})},
        )
        if stream is not None:
            size, chunks = stream
            _set_response_header(replay_response, "Content-Length", str(size))
            replay_response.body_stream = chunks
            replay_response.close = chunks.aclose
        return replay_response
    # Park it so a failure anywhere below can give the label back. Set AFTER the claim succeeds,
    # so losing the race above never releases the winner's row.
    request.state.idem_claim = intake.claim
    if intake.claim:
        # Keeps the claim's lease fresh while this call runs; `execute_call` cancels it on exit.
        request.lease = asyncio.create_task(_hold_claim_lease(request.state))
    if (end_user is not None and end_user.calls_per_day is not None
            and controls.enforces(Control.END_USER, entry)):
        await take_end_user_slot(end_user)

    drop_params: set[str] = set()
    streaming_free_result = False
    # Size of a metered 2xx relayed from disk (`spooled_response`); None when the body was read
    # into memory. Its usage evidence alone is never a replayable answer.
    spooled_bytes: int | None = None
    served_hit = False  # a cached hit — set where the archive answers instead of the vendor
    served_headers = None  # the reported-charge headers stored with the hit's answer, if any
    served_repeat = False  # …and this team had already paid for the question: the repeat price
    # The archive identities of this call's answer (question key + exact bytes), set where the
    # archive records or serves; kept on the audit row so `/calls/{id}/result` can find it.
    archive_key_hash: str | None = None
    archive_content_hash: str | None = None
    # That answer and its question, where they are kept as an object: handed over with the call's row.
    keep_as_object: dict | None = None
    called_at = utcnow_naive()
    recording_shed = False  # the recorder dropped this call's answer before writing it
    smoothed: list[str] = []  # what burst smoothing did (`wait=<ms>`, `retry=1`) - set on the relay path
    mk: MarketplaceCall | None = None
    own_tool_miss: dict | None = None
    ep: dict | None = None
    hub_row = None
    # A sponsored call reads none of the team's tools or connections, and brings its own rules.
    team = request.context.team = None if sponsored is not None else await _await_before_reserve(
        team_config.current(caller.org_id), request, call_ref)
    if sponsored_ep is not None:
        ep = sponsored_ep
    elif request.context.input.catalog_only:
        # This reviewed surface accepts only a catalog id. A same-named team tool cannot shadow it.
        ep = _catalog_endpoint_for(rest)
        if ep is None:
            raise ResolutionFailed("target_not_found", status_code=404, detail=(
                f"unknown catalog endpoint {rest!r} — use catalog_search for a valid endpoint id"))
    else:
        try:
            target = await _await_before_reserve(
                resolve_call_target(rest, caller, _resolve_call, team), request, call_ref)
            request.context.target = target
            tool, upstream_url = target.tool, target.upstream
            request.context.tool_name = tool.name
        except CallFailure as exc:
            # Not a tool → maybe a marketplace endpoint id (`treg call tikhub.tiktok.video.comments`).
            # Only the 404 falls through, so an org tool with the same name always wins.
            request.context.own_tool_names = getattr(exc, "own_tool_names", frozenset())
            ep = _catalog_endpoint_for(rest) if exc.status_code == 404 else None
            if ep is None and exc.status_code == 404 and (found := vendor_path_endpoint(
                    rest, request.method, request.query_params)) is not None:
                # `<provider>/<path>` with no own tool of that name: the catalog row on that
                # path, run as `/call/<id>?<path params>` (the params are consumed, never relayed).
                ep, path_params = found
                request.query_params = QueryValues(request.query_params.items + path_params)
            if ep is None:
                # Third and last: a hub tool (`<team-slug>.<name>`), only when nothing above
                # claimed the id — an own tool or a catalog id always wins.
                hub_row = (await hub_app.tool_for(db, rest, caller_org_id=caller.org_id,
                                                  caller_slug=caller.org.slug, caller_email=caller.email)
                                   if request.context.input.child_of is None else None) if exc.status_code == 404 else None
                if hub_row is None:
                    raise
            elif (isinstance(exc.detail, dict)
                    and str(exc.detail.get("hint", "")).startswith("your org has tool ")):
                own_tool_miss = exc.detail
    if ep is not None:
        request.context.endpoint_id = ep["id"]
        request.context.tool_name = ep["id"]
        request.context.provider = ep.get("provider")
    if hub_row is not None and end_user is not None:
        raise ResolutionFailed("end_user_unsupported", status_code=422, detail=(
            f"{END_USER_HEADER} works on catalog tools, not on hub tools"))
    if hub_row is not None:
        request.context.tool_name = hub_row.tool_id
        # A hub tool: the runner runs every step through THIS use case again (child contexts,
        # own hold ids `{run}:s{n}`), then assembles one reply. The parent owns the idempotency
        # label and the X-Treg-* stamping, exactly like a routed endpoint.
        await db.commit()   # no pooled connection held across the steps' own sessions
        try:
            body_bytes = await _await_before_reserve(request.body(), request, call_ref)
            try:
                with hub_limits.slot(caller.org_id):
                    response, charged = await hub_runner.run_hub_tool(
                        request.context, hub_row, body_bytes, upstream_client,
                        execute_call, audit_client=_client_name(request))
            except hub_limits.TeamBusy as busy:
                raise ResolutionFailed("hub_busy", status_code=429, detail={
                    "error": "hub_busy", "active": busy.active,
                    "max": hub_limits.MAX_RUNS_PER_TEAM, "retry_after_s": hub_limits.RETRY_AFTER_S,
                    "message": f"your team already has {busy.active} hub runs in flight; "
                               f"try again in {hub_limits.RETRY_AFTER_S} s"}) from None
        except asyncio.CancelledError:
            await _finish_cancelled_call(request, None, call_ref)
            raise
        except CallFailure as exc:
            request.state.call_audited = True
            charged = (int(exc.detail.get("charged_micro") or 0)
                       if isinstance(exc.detail, dict) else 0)
            request.state.call_cost_micro = charged
            if idem_key and charged > 0 and exc.kind == "hub_run_failed":
                error_body = jsontext.dumps_bytes({"detail": exc.detail},
                                                  allow_nan=False, separators=(",", ":"))
                try:
                    await _store_idempotent(
                        idem_key, caller, status_code=exc.status_code, body=error_body,
                        media_type="application/json", charged_micro=charged, metered=True,
                        call_ref=call_ref, terminal=True)
                except asyncio.CancelledError:
                    await _finish_cancelled_call(request, None, call_ref)
                    raise
                request.state.idem_claim = None
            if exc.kind != "hub_run_failed":   # the runner audits its own terminal failures
                audit.record_call(
                    org_id=caller.org_id, user_email=caller.email, tool_name=hub_row.tool_id,
                    method=request.method, path=rest, status_code=exc.status_code,
                    client=_client_name(request), refused_by=_refusal_kind(exc.status_code),
                    telemetry={"call_ref": call_ref, "endpoint_id": hub_row.tool_id,
                               "provider": "hub", "credential_tier": "hub", **_tag_telemetry(meta)})
            run_failed = exc.kind == "hub_run_failed"
            stopped_as = exc.detail.get("error") if run_failed and isinstance(exc.detail, dict) else None
            known = stopped_as in FAILURE_KINDS
            call_errors.emit(exc.status_code, org_id=caller.org_id, call_ref=call_ref, road="hub",
                             provider="hub", tier="hub",
                             refused_by=None if run_failed else _refusal_kind(exc.status_code),
                             failure=None if known else exc, kind=stopped_as if known else None,
                             answered=False)
            raise
        request.state.call_audited = True
        request.state.call_cost_micro = charged
        if idem_key:
            try:
                await _store_idempotent(idem_key, caller, status_code=response.status,
                                        body=await _drain(response), media_type="application/json",
                                        charged_micro=charged, metered=True, call_ref=call_ref)
            except asyncio.CancelledError:
                await _finish_cancelled_call(request, None, call_ref)
                raise
            request.state.idem_claim = None
        _set_response_header(response, "X-Treg-Cost-Micro", str(charged))
        _set_response_header(response, "X-Treg-Call-Id", call_ref)
        return response
    if ep is not None and ep.get("kind") == "routed":
        # A first-party routed endpoint (treg.<capability>): the router picks children and runs
        # each through THIS use case again (child contexts, own hold ids), then assembles one
        # answer. The parent owns the idempotency label and the X-Treg-* stamping below.
        started = _now_ms()

        def elapsed_ms() -> int:
            return _now_ms() - started

        try:
            reading = team.body if team is not None else (lambda body: body)
            if suppression.watches(ep):
                await _check_suppression(request, ep, await _await_before_reserve(
                    reading(_scan_read(request)), request, call_ref))
            request.context.quota_pending += ((caller.org_id, ep["id"]),)
            body_bytes = await _await_before_reserve(reading(request.body()), request, call_ref)
            response, charged = await routed.run_routed(
                request.context, ep, body_bytes, request.context.input.options.route_option,
                upstream_client, execute_call, elapsed_ms=elapsed_ms,
                audit_client=_client_name(request), keyed=bool(idem_key))
        except asyncio.CancelledError:
            if request.context.allowance_charged:
                # A child's charge stands: the claim stays pending for a retry to resolve.
                request.state.idem_claim = None
            await _finish_cancelled_call(request, None, call_ref)
            raise
        except CallFailure as exc:
            request.state.call_audited = True
            charged = (int(exc.detail.get("charged_micro") or 0)
                       if isinstance(exc.detail, dict) else 0)
            if exc.kind in routed._QUOTA_REFUSALS:
                request.state.call_cost_micro = 0
            elif exc.kind in ("route_caller_fault", "route_failed"):
                request.state.call_cost_micro = charged
            if idem_key and charged > 0 and exc.kind in ("route_caller_fault", "route_failed"):
                error_body = jsontext.dumps_bytes(
                    {"detail": exc.detail}, allow_nan=False, separators=(",", ":"))
                try:
                    await _store_idempotent(
                        idem_key, caller, status_code=exc.status_code, body=error_body,
                        media_type="application/json", charged_micro=charged, metered=True,
                        call_ref=call_ref, terminal=True,
                        route_variant=exc.headers.get("X-Treg-Route-Variant"),
                    )
                except asyncio.CancelledError:
                    await _finish_cancelled_call(request, None, call_ref)
                    raise
                request.state.idem_claim = None
            duration_ms = elapsed_ms()
            if sponsored is None:
                audit.record_call(
                    org_id=caller.org_id, user_email=caller.email, tool_name=ep["id"],
                    method=request.method, path=rest, status_code=exc.status_code,
                    client=_client_name(request), refused_by=_refusal_kind(exc.status_code),
                    api_key_id=caller.api_key_id, api_key_name=caller.api_key_name,
                    api_key_prefix=caller.api_key_prefix,
                    telemetry={"call_ref": call_ref, "endpoint_id": ep["id"], "provider": "treg",
                               "credential_tier": "routed", "cost_charged_micro": charged,
                               "duration_ms": duration_ms,
                               **_tag_telemetry(meta)})
            _routed_event(request, ep, exc.status_code, refused_by=_refusal_kind(exc.status_code),
                          charged=0, duration_ms=duration_ms, failure=exc)
            raise
        request.state.call_audited = True
        routed_pending = response.status == 202 and routed._header(response, "X-Treg-Route-Outcome") == "pending"
        request.state.call_cost_micro = None if routed_pending else charged
        _routed_event(request, ep, response.status, charged=None if routed_pending else charged,
                      duration_ms=(request.context.route_summary or {}).get("duration_ms"), response=response)
        if idem_key:
            try:
                await _store_idempotent(idem_key, caller, status_code=response.status,
                                        body=await _drain(response), media_type="application/json",
                                        charged_micro=charged,
                                        metered=True, call_ref=call_ref,
                                        response_retention_forbidden=_response_retention_forbidden(
                                            (request.context.route_summary or {}).get("served_by")),
                                        route_variant=routed._header(response, "X-Treg-Route-Variant"))
            except asyncio.CancelledError:
                await _finish_cancelled_call(request, None, call_ref)
                raise
            request.state.idem_claim = None
            if removed := suppression_answer.removed_of(response.raw_headers):
                await suppression_answer.remember_removed(call_ref, removed)
        if not routed_pending:
            _set_response_header(response, "X-Treg-Cost-Micro", str(charged))
        _set_response_header(response, "X-Treg-Call-Id", call_ref)
        return response
    if ep is not None:
        try:
            mk = await _await_before_reserve(resolve_marketplace_target(
                ep,
                method=request.method,
                query=request.query_params,
                has_body=request.has_body,
                read_body=((lambda: _scannable_or_empty(request)) if suppression.watches(ep)
                           else request.body),
                caller=caller,
                resolve_call=_resolve_call,
                request_headers=request.headers,
                authorization_method=request.context.input.options.authorization_method,
                call_ref=call_ref,
                log_would_refuse=not request.context.input.routed_child,
                skip_own_key=request.context.input.own_key_fallback,
                end_user=end_user,
                sponsored=sponsored is not None,
                capability_pin=controls.enforces(Control.CAPABILITY_PIN, entry),
                capability_pins=sponsored.pins if sponsored is not None else None,
                sponsor_source=sponsored.source if sponsored is not None else "",
                team=team,
            ), request, call_ref)
        except CallFailure as mkexc:
            # Catalog resolution is allowed to fall through from a named miss, but its own 404 must
            # not discard the useful fact discovered there: this org already has a nearby own tool.
            if mkexc.status_code == 404 and own_tool_miss is not None:
                mkexc.detail = {
                    "error": mkexc.detail,
                    "hint": own_tool_miss["hint"],
                    "did_you_mean": own_tool_miss["did_you_mean"],
                }
            # A malformed marketplace call (wrong method, missing param, no credential, 502) must
            # still leave a trace — it's exactly the row the caller will come asking about.
            request.state.call_audited = True
            refused = ("capacity" if mkexc.kind == "provider_capacity"
                       else "paused" if mkexc.kind == "provider_paused"
                       else _refusal_kind(mkexc.status_code))
            # Unresolved, so no credential tier; the provider is the catalog row's.
            request.context.provider, request.context.refused_by = ep.get("provider"), refused
            if sponsored is None:
                audit.record_call(
                    org_id=caller.org_id, user_email=caller.email, tool_name=ep["id"],
                    method=request.method, path=rest, status_code=mkexc.status_code,
                    client=_client_name(request), refused_by=refused,
                    api_key_id=caller.api_key_id, api_key_name=caller.api_key_name,
                    api_key_prefix=caller.api_key_prefix,
                    telemetry={"call_ref": call_ref,
                               "endpoint_id": ep["id"], "provider": ep.get("provider"),
                               **_tag_telemetry(meta)})
            call_event_app.emit(
                "call", org_id=caller.org_id, endpoint_id=ep["id"], call_ref=call_ref,
                client=_client_name(request), provider=ep.get("provider"),
                status_code=mkexc.status_code, refused_by=refused,
                input_meta=_funding_meta(request, None, failure=mkexc))
            call_errors.emit(mkexc.status_code, org_id=caller.org_id, call_ref=call_ref,
                             road="catalog", endpoint_id=ep["id"], provider=ep.get("provider"),
                             refused_by=refused, failure=mkexc, answered=False)
            analytics.capture(caller.email, "tool_called",
                _tool_called_props(request.method, request.context.input.client, tool_name=ep["id"],
                                   status_code=mkexc.status_code, call_ref=call_ref,
                                   team=caller.org.slug, own_tool=False, refused_by=refused,
                                   answered=False)
                | {"provider": ep.get("provider"), "endpoint_id": ep["id"], "capacity_signal": None,
                   "failure_kind": mkexc.log_kind or mkexc.kind, **(_funding_meta(request, None) or {})},
                groups={"team": caller.org.slug})
            raise
        tool, upstream_url, drop_params = mk.tool, mk.upstream, mk.consumed
        request.context.marketplace = mk
        request.context.tool_name = tool.name
        mk.deferred = request.context.deferred_settles
        mk.routed_allowance = bool(request.context.routed_allowance)
    if options.free_owned_poll_only and (mk is None or not mk.free_owned_poll):
        raise ResolutionFailed("poll_not_free", status_code=409,
                               detail="Automatic polling stopped because this check is no longer free on treg's key.")
    try:
        slot_day = await _await_before_reserve(
            authorize_call(
                caller=caller,
                tool=tool,
                upstream_url=upstream_url,
                method=request.method,
                entry=entry,
                headers=request.headers.raw,
                query=request.query_params.items,
                deny_rules=sponsored.deny_rules if sponsored is not None else None,
                team=team,
                endpoint=ep, tier=mk.tier if mk is not None else "tool", route=request.context.input.route,
            ),
            request,
            call_ref,
        )
    except CallFailure as exc:
        # The router audits this refusal; the root request log names it the same way.
        request.context.refused_by = _refusal_kind(exc.status_code)
        raise

    # The caller's own request bytes, read ONCE when it is safe to buffer them, so a failure can be
    # explained later (see models.CallRecord.error_request). Metered JSON calls already require full
    # buffering. Otherwise only a declared body at or below 64 KiB is cached; large and chunked uploads
    # keep streaming and still retain their query-param half if they fail. Starlette's request cache
    # lets relay stream the same bytes after this read.
    # Named `caller_body`: `body` in this function is the buffered RESPONSE, and confusing the two
    # would file the provider's answer as the caller's request.
    caller_body = b""
    content_length = request.headers.get("content-length")
    small_declared_body = False
    if content_length is not None:
        try:
            small_declared_body = 0 <= int(content_length) <= _ERROR_CALLER_BODY_MAX
        except ValueError:
            small_declared_body = False
    caller_body_read = False
    if not suppression.enabled():
        watched_ep = None
    elif mk is not None:
        watched_ep = catalog_store.load().by_id.get(mk.endpoint_id)
    else:
        watched_ep = (suppression.endpoint_for_upstream(upstream_url, request.method, request.query_params)
                      if upstream_url else None)
    watched = suppression.watches(watched_ep)
    optout_seen = (not watched and suppression.enabled()
                   and suppression.seen_elsewhere(
                       suppression.query_pairs(request.query_params.multi_items(), request.raw_query or ""),
                       request.raw_rest))
    scan = _ScanRead()
    if watched:
        try:
            scan = await _await_before_reserve(_scan_read(request), request, call_ref)
            caller_body = scan.body
            caller_body_read = request.has_body and not scan.too_large and not scan.compressed
        except CallFailure:
            raise
        except Exception:  # noqa: BLE001 — a caller that hung up must not become a 500 here
            caller_body = b""
    elif request.has_body and ((mk is not None and mk.metered) or small_declared_body):
        try:
            caller_body = await _await_before_reserve(request.body(), request, call_ref)
            caller_body_read = True
        except CallFailure:
            raise
        except Exception:  # noqa: BLE001 — a caller that hung up must not become a 500 here
            caller_body = b""

    # Snapshot the audit identity NOW: a failed reserve rolls the session back, expiring the ORM
    # instances behind `caller` — reading them inside a later _audit would raise MissingGreenlet.
    audit_org_id, audit_email, audit_tool = caller.org_id, caller.email, tool.name
    audit_slug = caller.org.slug  # PostHog group key — must match the browser's posthog.group('team', slug)

    cache_diagnostics: dict = {"cache_outcome": "not_attempted", "cache_mode": archive.mode()}

    # Filled once the bindings load, below; a refusal before that knows no provider yet.
    secrets: dict[int, Secret] = {}

    def _retention_forbidden() -> bool:
        if mk is not None:
            return _response_retention_forbidden(mk.endpoint_id)
        catalog = catalog_store.load()
        if any(catalog.retention_forbidden(s.provider) for s in secrets.values()):
            return True
        host = (urlsplit(upstream_url).hostname or "").rstrip(".")
        return any(
            host == urlsplit(profile.base_url).hostname
            for service in catalog.providers_forbidding_retention()
            if (profile := oauth_providers.get(service))
        )

    def _answered(whole: bytes | None) -> None:
        request.answered = suppression_rehearse.Answered(
            mk.endpoint_id if mk is not None else None, upstream_url, request.method, request.query_params, whole)

    def _archive_answer(answer: bytes, *, origin_org_id: int | None) -> None:
        """Hand a live 2xx answer to the archive's recorder, which never raises and never waits."""
        nonlocal archive_key_hash, archive_content_hash, recording_shed, keep_as_object
        url = archive.key_url(upstream_url, list(request.query_params.multi_items()), drop_params or set())
        headers = {k: request.headers.get(k, "") for k in ("accept", "accept-language")}
        media_type = next((v.decode("latin-1") for k, v in response.raw_headers if k.lower() == b"content-type"), "")
        if as_object:
            archive_key_hash = archive.cache_key(
                request.method, mk.endpoint_id, url, caller_body, headers, scope=cache_scopes[0])
            archive_content_hash = archive.content_hash(answer)
            keep_as_object = dict(
                org_id=audit_org_id, call_ref=call_ref, called_at=called_at,
                endpoint_id=mk.endpoint_id, key_hash=archive_key_hash, method=request.method, url=url,
                status_code=response.status, media_type=media_type, request=caller_body, answer=answer)
            return
        observation = archive.archive_bodies.StorageReport(
            call_ref=call_ref, emit=lambda props: analytics.capture(
                audit_email, "archive_body_stored", props, groups={"team": audit_slug}))
        archive_key_hash, archive_content_hash = archive.record(
            method=request.method, endpoint_id=mk.endpoint_id, provider=mk.provider,
            url=url, caller_body=caller_body, headers=headers, status_code=response.status, media_type=media_type,
            body=answer, observation=observation, origin_org_id=origin_org_id, scope=cache_scopes[0],
            response_headers=response.raw_headers)
        recording_shed = observation.dropped

    async def _check_answer(answer: bytes, content_type: str, content_encoding: str = "") -> suppression_answer.Checked | None:
        """The answer checked against the opt-out list: the cut answer when rows or direct result
        links went, else None."""
        checked = await suppression_answer.check_answer(
            watched_ep, answer, content_type=content_type, content_encoding=content_encoding,
            own_key=not (mk is not None and (mk.metered or mk.free_owned_poll)),
            job_endpoint_id=mk.job_endpoint_id if mk is not None else None)
        return checked if checked.changed else None

    def _capture(props: dict) -> None:
        analytics.capture(audit_email, "tool_called", props | cache_diagnostics |
                          {"archive_body_write": get_settings().archive_body_write},
                          groups={"team": audit_slug})

    def _result_diagnostics(result: catalog_results.Result | None) -> None:
        result_aware = catalog_results.has_result_rules(mk.endpoint_id)
        state = result.state if result else "unknown"
        cache_diagnostics.update(
            result_state=state,
            result_reason=result.reason if result else "async_submission",
            cache_result_policy="hit_miss" if result_aware else "legacy",
            cache_admission=("eligible" if state == "found" else state) if result_aware else "not_applicable")

    def _overflow_event(props: dict, outcome, charged: int) -> dict:
        """Both attempts have audit rows, but the product event describes the answer served."""
        status = outcome.response.status
        result = catalog_results.classify(mk.endpoint_id, status, outcome.body)
        _result_diagnostics(result)
        props.pop("failure_kind", None)
        # The root request log, too, reports the answer the caller got, not the direct attempt.
        request.context.credential_tier, request.context.refused_by = "platform-overflow", None
        return props | {"status_code": status, "outcome": _outcome(status, None, answered=True),
                        "refused_by": None, "tier": "platform-overflow", "hit": result.hit,
                        "served_via": f"overflow:{outcome.aggregator}", "charged_micro": charged,
                        "observed_micro": outcome.observed_micro if outcome.observed_micro is not None else charged,
                        "response_bytes": len(outcome.body)}

    # The provider's share of `duration_ms`: from sending the request until its answer is read (or,
    # when treg streams it on, until the headers arrive). Excludes token refresh, archive lookup, a
    # `retry-after` sleep and treg's own work. None when no request reached the provider.
    upstream_ms: int | None = None
    never_left = False

    def _audit(status_code: int, *, observed_micro: int | None = None, charged_micro: int | None = None,
               duration_ms: int | None = None, response_bytes: int | None = None,
               refused_by: str | None = None, hit: bool | None = None, verdict: str | None = None,
               outcome: str | None = None,
               error_request: str | None = None, error_response: str | None = None,
               capacity_signal: str | None = None, answered: bool = True,
               defer_analytics: bool = False, async_submission: bool = False,
               answer_body: bytes | None = None, failure: CallFailure | None = None,
               provider_error: tuple[bytes, tuple] | None = None,
               forget_request: bool = False) -> dict | None:
        """Records the audit row now. The PostHog mirror goes out now too, unless
        `defer_analytics`: then the props come back for the caller to `_capture` once it knows
        whether overflow turned this attempt into an answer. `forget_request` (an opt-out
        refusal) keeps only the provider's origin as the path, no params hash and no call event."""
        nonlocal keep_as_object
        # Audit the attempt too — failures are results worth recording. A marketplace call additionally
        # carries its telemetry (which endpoint, which credential tier, what it cost): still
        # fire-and-forget, because the money itself already landed synchronously in the ledger.
        request.state.call_audited = True  # the refusal fallback in _mark_treg_own_errors stands down
        # The root request log's outcome: whose account answered and whether treg refused first.
        request.context.refused_by = refused_by
        if mk is not None:
            request.context.provider, request.context.credential_tier = mk.provider, mk.tier
        telemetry: dict = {"call_ref": call_ref}
        if request.context.input.surface:  # a reshaped answer: never read back as the archived bytes
            telemetry["surface"] = request.context.input.surface
        if meta.tags or meta.end_user_id is not None:
            # Own-tool calls carry tags too: a builder's usage report has to account for every call
            # their user made, not only the ones that spent treg's money.
            telemetry |= _tag_telemetry(meta)
        if mk is not None:
            telemetry |= {
                **({"kind": "async_poll"} if mk.free_owned_poll else {}),
                "endpoint_id": mk.endpoint_id, "provider": mk.provider, "credential_tier": mk.tier,
                **({"cached": True} if served_hit else {}),
                # An org credential riding treg's pay-per-use OAuth app: tier stays tool/credential
                # (the credential IS theirs), this says who the upstream billed.
                **({"oauth_billed": True} if mk.billed_oauth else {}),
                "cost_estimated_micro": mk.estimate_micro or None,  # informational on tiers 1/2
                "cost_observed_micro": observed_micro,
                "cost_charged_micro": charged_micro,
                "duration_ms": duration_ms, "upstream_ms": upstream_ms, "response_bytes": response_bytes,
                **({} if forget_request else {"params_hash": mk.params_hash}),
                **({"hit": hit} if hit is not None else {}),
                **({"verdict": verdict} if verdict is not None else {}),
                **({"outcome": outcome} if outcome is not None else {}),
                **({"archive_key_hash": archive_key_hash,
                    "archive_content_hash": archive_content_hash} if archive_key_hash else {}),
            }
        if keep_as_object is not None:
            telemetry["request_text"] = call_object_writer.record(**keep_as_object)
            keep_as_object = None
        # Failed own-key and own-tool calls retain the same redacted, admin-only evidence as
        # marketplace failures. Successes remain empty and `/calls` never exposes these columns.
        if (error_request or error_response) and not _retention_forbidden():
            telemetry |= {"error_request": error_request, "error_response": error_response}
        if sponsored is None:
            audit.record_call(
                org_id=audit_org_id, user_email=audit_email, tool_name=audit_tool,
                method=request.method, path=_origin(upstream_url) if forget_request else upstream_url,
                status_code=status_code,
                client=_client_name(request), refused_by=refused_by, telemetry=telemetry,
                api_key_id=caller.api_key_id, api_key_name=caller.api_key_name,
                api_key_prefix=caller.api_key_prefix, async_submission=async_submission, called_at=called_at,
            )
        call_errors.emit(
            status_code, org_id=audit_org_id, call_ref=call_ref,
            road="catalog" if mk is not None else "own_tool",
            endpoint_id=mk.endpoint_id if mk is not None else None,
            provider=mk.provider if mk is not None else None,
            tier=mk.tier if mk is not None else "tool", refused_by=refused_by, failure=failure,
            billed_oauth=mk is not None and mk.billed_oauth, answered=answered,
            body=provider_error[0] if provider_error else None,
            headers=provider_error[1] if provider_error else None,
            host=tool.host if mk is None else None)
        if mk is not None:
            # The call event (application/call_events.py): fire-and-forget like the row above,
            # its bodies read later in the sink's flusher, never here.
            if not forget_request:
                call_event_app.emit(
                    "async_submit" if async_submission else "call",
                    org_id=audit_org_id, endpoint_id=mk.endpoint_id, call_ref=call_ref,
                    query_items=request.query_params.multi_items(), request_body=caller_body,
                    answer_status=status_code,
                    answer_body=None if _retention_forbidden() else answer_body,
                    answers_allowed=caller.org.archive_opt_out_at is None and not _retention_forbidden(),
                    client=_client_name(request), provider=mk.provider, credential_tier=mk.tier,
                    status_code=status_code, refused_by=refused_by, hit=hit, verdict=verdict,
                    cached=served_hit, cost_estimated_micro=mk.estimate_micro or None,
                    cost_charged_micro=charged_micro, upstream_ms=upstream_ms,
                    duration_ms=duration_ms, served_by=mk.endpoint_id,
                    archive_key_hash=archive_key_hash, archive_content_hash=archive_content_hash,
                    input_meta=_funding_meta(request, mk, failure=failure))
            _log_failed_child(org_id=audit_org_id, call_ref=call_ref, mk=mk, status=status_code,
                              reached_provider=request.context.reached_provider and not never_left,
                              refused_by=refused_by, upstream_ms=upstream_ms,
                              duration_ms=duration_ms)
        props = _tool_called_props(
            request.method, request.context.input.client, tool_name=audit_tool, status_code=status_code, call_ref=call_ref,
            team=audit_slug, own_tool=mk is None, refused_by=refused_by, answered=answered, duration_ms=duration_ms,
            cached=served_hit, smoothed=" ".join(smoothed) or None, hit=hit,
            response_bytes=response_bytes, optout_seen=optout_seen)
        if failure is not None:
            props["failure_kind"] = failure.log_kind or failure.kind
            if failure.sponsor_reason is not None:
                props["sponsor_refusal_reason"] = failure.sponsor_reason
        if mk is not None:
            props |= {"provider": mk.provider, "endpoint_id": mk.endpoint_id,
                      "tier": mk.tier, "metered": mk.metered, "cost_type": mk.cost_type,
                      "charged_micro": charged_micro, "observed_micro": observed_micro,
                      "capacity_signal": capacity_signal, "probe": mk.probe_lock_id is not None,
                      "key_slot": mk.key_slot, **(_funding_meta(request, mk) or {})}
            if mk.sponsored:
                props["sponsored_charge_micro"] = mk.sponsored_charge_micro
        else:
            props["provider"] = urlsplit(upstream_url).hostname or ""
        if defer_analytics:
            return props
        _capture(props)
        return None

    async def _open_credentials(secrets: dict[int, Secret], *, audit: bool = True) -> None:
        # KMS-sealed values open over the network: callers end the DB phase first. Inside the
        # main try the shared failure path records the attempt, so it is not recorded here.
        try:
            await credential_cipher.open_for_call(secrets.values())
        except Exception as exc:
            if audit:
                _audit(502, answered=False)
            raise GatewayFailed(
                "credential_unavailable", status_code=502,
                detail="a stored credential could not be opened") from exc

    # Load every secret the bindings need BEFORE the money gate (api does the DB work; proxy stays
    # I/O-free): whether this call is METERED can depend on the credential itself — a registry X
    # connect rides treg's pay-per-use app, so the org's "own" oauth secret is exactly what makes
    # the call billable. Nothing is reserved yet, so a load failure here leaves no hold behind.
    try:
        if end_user is not None and mk is None:
            raise ResolutionFailed("end_user_unsupported", status_code=422, detail=(
                f"{END_USER_HEADER} works on catalog tools, not on your own tools: call the "
                "provider's catalog tool by its id"))
        # A platform binding carries no secret_id — its value comes from settings at relay time.
        for sid in {b["secret_id"] for b in tool.bindings if b.get("secret_id") is not None}:
            secret = await _await_before_reserve(db.get(Secret, sid), request, call_ref)
            if (secret is None or secret.org_id != caller.org_id
                    or secret.end_user_id not in (None, end_user[0] if end_user else None)):
                raise CallFailure(
                    "credential_missing", status_code=409, detail="a bound secret is missing")
            secrets[sid] = secret
    except CallFailure as exc:
        _audit(exc.status_code, refused_by=_refusal_kind(exc.status_code), failure=exc)  # the attempt is a record too
        raise
    # A connection of a paused provider (TREG_PAUSED_PROVIDERS) is kept but not used: its own tool
    # and a URL passthrough to its hosts resolve to the tool bound to it. Refused here, before the
    # money gate and before a token refresh or the relay could reach the provider.
    paused = next((s.provider for s in secrets.values() if oauth_providers.is_paused(s.provider)), None)
    if paused is not None:
        _audit(503, refused_by="paused", answered=False)
        raise provider_paused(paused)
    billed_provider = _oauth_billed_provider(secrets)
    if billed_provider is not None:
        mk = await _await_before_reserve(_billed_marketplace(
            mk, billed_provider, tool, upstream_url,
            method=request.method,
            query=request.query_params,
            has_body=request.has_body,
            read_body=(lambda: _scannable_or_empty(request)) if watched else request.body,
        ), request, call_ref)
        request.context.endpoint_id = mk.endpoint_id

    # Enforce mode: a people tool's 2xx answer is checked before the caller gets it, a job's
    # result read by a poll or a fetch included.
    answer_checked = watched and suppression_answer.enforcing(watched_ep)
    # The answer comes on treg's key: metered, or an owned free poll of a job treg's key started.
    on_treg_key = mk is not None and (mk.metered or mk.free_owned_poll)
    if watched:
        try:
            await _check_suppression(request, watched_ep, scan, upstream_url or "")
            if answer_checked and mk is not None and mk.metered:
                await db.commit()
                await suppression_paid.refuse_if_held(caller.org_id, mk.endpoint_id, mk.params_hash)
        except CallFailure as exc:
            _audit(exc.status_code, charged_micro=0, refused_by=_refusal_kind(exc.status_code),
                   answered=False, error_response=f"treg: {exc.kind}", failure=exc, forget_request=True)
            await return_daily_slot(caller, slot_day)
            raise
    if sponsored is not None:
        # The sponsor point decides in place of `call_admission` (which never sees a sponsored
        # call); from its grant on, `execute_call` hands the grant back on every path.
        try:
            await _await_before_reserve(sponsored_call.admit(request.context, mk), request, call_ref)
        except CallFailure as exc:
            _audit(exc.status_code, charged_micro=0, refused_by="sponsor", answered=False, failure=exc)
            raise
    if mk is not None and mk.metered and controls.enforces(Control.CALL_ADMISSION, entry):
        # Before anything reaches the provider on treg's account: the public-resource check below,
        # the direct reserve and an overflow-only attempt all spend it.
        try:
            await _await_before_reserve(admission.admit(db, mk, caller, request.context.input.origin), request,
                                        call_ref)
        except CallFailure as exc:
            # treg wrote this refusal and it holds no credential, so it is recorded as it stands.
            _audit(exc.status_code, charged_micro=0, refused_by=_refusal_kind(exc.status_code),
                   answered=False, error_response=f"treg: {exc.detail}"[:_ERROR_RESPONSE_MAX],
                   failure=exc)
            raise
    if mk is not None:
        mk.deferred = request.context.deferred_settles
        mk.routed_allowance = bool(request.context.routed_allowance)
    if mk is not None and mk.team_account:
        # treg's key on a provider with team accounts: the team's own sub-account key, held for
        # this call only. It is opened (the account too, the first time) after the database phase
        # and before any hold, so a refusal here leaves nothing to release (team-accounts.md).
        await db.commit()
        try:
            await _await_before_reserve(team_accounts_app.hold_key_for_call(
                caller.org_id, mk.team_account, upstream_client), request, call_ref)
        except CallFailure as exc:
            _audit(exc.status_code, charged_micro=0, refused_by=_refusal_kind(exc.status_code),
                   answered=False, failure=exc)
            raise
    if mk is not None and mk.tier == "platform" and mk.public_resource_ids:
        # Resolution already proved these ids are absent from every org's durable assignments.
        # End the DB phase before asking the provider whether each is an approved public resource.
        await db.commit()
        await _open_credentials(secrets)
        try:
            await _await_before_reserve(
                _verify_public_managed_resources(mk, secrets, upstream_client), request, call_ref)
        except CallFailure as exc:
            _audit(exc.status_code, refused_by=_refusal_kind(exc.status_code), answered=False,
                   failure=exc)
            raise

    if mk is not None and mk.metered:
        _set_caller_max_cost(request, mk)

    async def _serve_overflow_instead(*, status: int, note: str, force_trigger: str, refusal,
                                      keep_refusal: bool = False) -> UpstreamResponse:
        """No direct answer exists (treg's own account is out, or its rate window is full) and no
        parent hold is open: the child cycle may serve the same endpoint through an aggregator.
        `refusal()` is the failure raised when it does not; with `keep_refusal` it also replaces
        the child cycle's own failure."""
        caller_org = _required_caller_org(caller)
        pending = _audit(status, charged_micro=0, refused_by="capacity", error_response=note,
                         defer_analytics=True)
        try:
            outcome = await overflow_cycle.maybe_overflow(
                mk=mk, caller=caller, meta=meta, call_ref=call_ref, status=status,
                headers=httpx.Headers(()), body=b"", method=request.method,
                query_items=request.query_params.multi_items(), caller_body=caller_body,
                client=upstream_client, audit_client=_client_name(request), force_trigger=force_trigger,
                before_outbound=lambda: _admit_org_endpoint(request, mk.endpoint_id))
            request.context.overflow_vendor_answered = bool(outcome and outcome.vendor_answered)
        except asyncio.CancelledError:
            _capture(pending)
            await _finish_cancelled_call(request, mk, call_ref, trusted_org_id=caller_org)
            raise
        except CallFailure as exc:
            _capture(pending if keep_refusal else _child_refusal(pending, exc))
            request.state.call_cost_micro = 0
            if exc.kind in _MEMBER_SPEND_REFUSALS:
                await return_daily_slot(caller, slot_day)
            if keep_refusal:
                raise refusal() from None
            raise
        if outcome is None or not outcome.served or outcome.response is None:
            _capture(pending)  # a refusal after all
            request.state.call_cost_micro = 0
            raise (outcome.failure if outcome is not None and outcome.failure is not None
                   and (outcome.withheld or not keep_refusal) else refusal())
        response, body, charged = outcome.response, outcome.body, outcome.charged_micro
        _capture(_overflow_event(pending, outcome, charged))
        if idem_key:
            try:
                await _store_idempotent(idem_key, caller, status_code=response.status, body=body,
                                        media_type=_response_header(response, "content-type"),
                                        charged_micro=charged,
                                        metered=True, call_ref=call_ref,
                                        response_retention_forbidden=_retention_forbidden())
            except asyncio.CancelledError:
                await _finish_cancelled_call(
                    request, mk, call_ref, response, trusted_org_id=caller_org)
                raise
            request.state.idem_claim = None
            if outcome.removed:
                await suppression_answer.remember_removed(call_ref, outcome.removed)
        _set_response_header(response, "X-Treg-Cost-Micro", str(charged))
        _set_response_header(response, "X-Treg-Reserved-Micro", None)
        _set_response_header(response, "X-Treg-Call-Id", call_ref)
        _set_response_header(response, "X-Treg-Served-Via", f"overflow:{outcome.aggregator}")
        if outcome.removed:
            _set_response_header(response, suppression_answer.HEADER, str(outcome.removed))
        return response

    if mk is not None and mk.skip_direct:
        # The resolver knows treg's own account is out and an overflow route is on: no direct
        # attempt, no parent hold - straight to the child cycle. The DB phase ends here; the child
        # places its own hold and the aggregator answers with none open.
        await db.commit()

        def _exhausted():
            from .resolve import _provider_capacity_unavailable
            return _provider_capacity_unavailable(
                _catalog_endpoint_for(mk.endpoint_id) or {"id": mk.endpoint_id},
                mk.provider, capacity_view.exhausted_until(
                    mk.provider, mk.endpoint_id, metered=capacity_marks.spends_balance(mk.cost_type)))
        return await _serve_overflow_instead(
            status=503, note="treg: own account exhausted - trying overflow",
            force_trigger="exhausted", refusal=_exhausted)

    # Metered — treg's own money is about to be spent (tier 4's platform key, or a registry OAuth
    # connect on a pay-per-use app), so take the money FIRST. Dispatch admission below releases
    # this hold if a later local check or endpoint quota refuses the call. A sponsored call moves
    # no money: resolution already made it holdless.
    if mk is not None and mk.metered and not mk.sponsored:
        # Secret reads above opened the dependency session. Release its pool slot before the
        # credentials open over the network and before the reservation's own transaction.
        await db.commit()
        await _open_credentials(secrets)
        # Rendered BEFORE the reserve while `tool` is live. The application closes its reservation
        # session before returning a 402, so refusal evidence cannot rely on a later ORM load.
        refusal_secrets = _safe_secret_renderings(tool, secrets)
        request.context.finalization = FinalizationState.PENDING
        try:
            if request.backpressure is None:
                request.backpressure = await backpressure_admit(caller.org_id)
            # Before every reserve path: holdless and allowance reserves take no hold to gate on.
            await trial.take_place(mk, caller)
            await _platform_reserve(mk, caller, meta=meta, call_ref=call_ref, allow_holdless=True,
                                    allow_allowance=True, mark_in_flight=bool(idem_key))
            request.context.finalization = FinalizationState.OPEN
        except asyncio.CancelledError:
            await _finish_cancelled_call(request, mk, call_ref)
            raise
        except CallFailure as exc:
            # A call refused for MONEY (402 empty balance / 429 daily cap) must appear in the activity
            # feed, charged 0. Keep the detail: every 429 maps to `cap`, which covers a member call cap, a
            # tag call or spend cap, the platform ceiling, a trial allowance and a demo-IP limit, and only
            # `exc.detail` says which. This runs inside `mk.metered` and before relay, so no provider
            # content reaches it. A tag-cap detail carries the tag's `val`, the caller's own identifier,
            # bounded by the same redaction and retention as the request bodies. A limit that could
            # not be read is treg's capacity, not the caller's cap.
            _audit(exc.status_code, charged_micro=0, failure=exc,
                   refused_by=("balance" if exc.status_code == 402
                               else "capacity" if exc.kind in LIMIT_CHECK_UNAVAILABLE else "cap"),
                   error_response=(
                       _ERROR_MASKING_FAILED if refusal_secrets is None else
                       _redact_snippet(f"treg: {exc.detail}", refusal_secrets,
                                       _ERROR_RESPONSE_MAX)))
            refunds = [trial.finish_place(mk, keep=False)]
            if exc.kind in _MEMBER_SPEND_REFUSALS:
                refunds.append(return_daily_slot(caller, slot_day))
            await _compensate(*refunds)
            raise
        except Exception:
            # Infrastructure trouble (a pool checkout timeout, a dropped connection): nothing was
            # sent, so the trial place goes back and the original error propagates.
            await trial.finish_place(mk, keep=False)
            raise
    body = b""
    cut: suppression_answer.Checked | None = None  # the answer without the opted-out rows, when any went
    task_answer: bytes | None = None
    task_answer_read = False
    response: UpstreamResponse | None = None
    sent = False   # the request left for the provider: a cancel from here on may follow its effect
    own_credit_key = None
    started = _now_ms()
    try:
        # treg keeps oauth tokens fresh: refresh in place if stale, before injecting. Inside the
        # try on purpose — a failed refresh after a reserve must release the hold (502 path below).
        await db.commit()
        await _open_credentials(secrets, audit=False)
        for secret in secrets.values():
            try:
                await oauth.ensure_fresh(secret, db, upstream_client)
            except Exception as exc:
                raise GatewayFailed(
                    "refresh_failed", status_code=502,
                    detail=f"oauth refresh failed: {exc}") from exc
        request.context.credentials = secrets
        # End the DB phase before network I/O. The session is `expire_on_commit=False`, so
        # `tool`/`secrets`/`caller.org` stay usable without a reload.
        await db.commit()
        await _open_credentials(secrets, audit=False)  # a value the refresh just replaced
        share_slot = NO_SLOT
        inflight_slot = None
        rl = None
        try:
            platform_tier = mk is not None and mk.tier == "platform"
            raw_headers = tuple(request.headers.raw)
            if platform_tier:
                raw_headers = scope_shared_idempotency_key(
                    raw_headers, caller.org_id, pinned_tags=caller.membership.pinned_tags)
                raw_headers = identify_as_treg(raw_headers)
                raw_headers = tag_shared_client(
                    raw_headers, catalog_store.load().client_headers.get(mk.provider),
                    mk.provider, caller.org_id)
            query_items = tuple(request.query_params.multi_items())
            query_items += _ceiling_query(mk, query_items)
            upstream_request = UpstreamRequest(
                method=request.method,
                raw_headers=raw_headers,
                query_items=query_items,
                body_stream=request.stream,
                has_body=request.has_body,
                body_read=request.body,
            )
            upstream_request = _with_ceiling_body(upstream_request, mk, caller_body, caller_body_read)
            if platform_tier:
                # Burst smoothing, half one: many callers share treg's key, so a call that would exceed the
                # provider's published rate waits briefly (in-process, no DB) instead of being relayed into a
                # 429 nobody can fix. Beyond the cap it proceeds; nothing is ever refused here. The account,
                # when resolution left it open, is picked here and its token taken below with no await
                # between: a burst arriving together spreads over the accounts.
                keyslots.assign(mk)
                upstream_request = dataclasses.replace(upstream_request, raw_headers=tag_partner(
                    upstream_request.raw_headers, catalog_store.load().partner_headers.get(mk.provider),
                    mk.provider, mk.tool))
                rl = keyslots.rate_bucket(mk.provider, mk.endpoint_id, mk.key_slot)
                if rl is not None:
                    waited = await provider_limiter.acquire(*rl)
                    if waited:
                        smoothed.append(f"wait={waited}")
            # The archive's serve path (docs/context/architecture/archive.md): a fresh stored answer
            # replaces ONLY the network trip. Reserve already ran; settle, audit and the cost header run
            # below unchanged, and the hit is tagged `cached`.
            served = None
            # A team that opted out of the archive (archive.md, "Opting out") is never answered
            # from it and never recorded into it, on any tier: no lookup, no record, and so no
            # key hash reaches the settle to mark the team against the question. Read off the
            # org row the caller already carries - no query on the call path.
            # A call on an end user's connection stays out of it too: the answer is that person's, and
            # both another end user's call and a later account of theirs could share its key.
            # Nor is a sponsored call: the archive is off on that path, so it reads nothing per call.
            on_end_user = any(s.end_user_id is not None for s in secrets.values())
            # A team account's answer is that team's alone (team-accounts.md), while a platform
            # answer in the archive is public: it never enters it.
            on_team_account = mk is not None and bool(mk.team_account)
            archive_opted_out = (caller.org.archive_opt_out_at is not None or on_end_user
                                 or sponsored is not None or on_team_account)
            if archive_opted_out:
                cache_diagnostics["cache_outcome"] = (
                    "sponsored" if sponsored is not None else "end_user" if on_end_user
                    else "team_account" if on_team_account else "org_opt_out")
            # An own-key catalog call (tier 1/2, never metered) takes part in the archive too:
            # it may be answered from a stored answer (free — the team's key is never billed)
            # and its own answer is recorded for the team, provided the question is fully
            # known (a streamed caller body was never read and cannot key).
            own_key_cacheable = (
                mk is not None and not archive_opted_out
                and not mk.metered and mk.tier in ("tool", "credential")
                and not mk.free_owned_poll and (caller_body_read or not request.has_body))
            gives_end_user_job = (end_user is not None and mk is not None
                                  and async_task_app.names_jobs(mk))
            own_key_archivable = (
                own_key_cacheable and archive.recording()
                and archive.storable(catalog_store.load().by_id.get(mk.endpoint_id)))
            # Only a row marked `echoes_credential` (its provider writes the injected credential
            # into a successful answer) is held whole and searched; every other answer is relayed
            # as it comes. After the OAuth refresh above, so a replaced token is the one masked.
            echoes = mk is not None and bool(
                (catalog_store.load().by_id.get(mk.endpoint_id) or {}).get("echoes_credential"))
            answer_masks = answer_mask(tool, secrets) if echoes else AnswerMask(())
            issued_token = (getattr(oauth_providers.get(mk.provider), "issued_token", "")
                            if on_end_user and mk is not None else "")
            own_key_masked = (
                mk is not None and not mk.metered and mk.tier in ("tool", "credential")
                and not mk.free_owned_poll and bool(answer_masks))
            # Whose question this is (archive.sharing): the org's own credential - an API key or
            # an OAuth token, metered or not - confines the answer to the org, or to the
            # connection on an `own_account` endpoint, by keying it. The tags are the scopes this
            # caller may READ, most specific first; the first is where its answer is recorded.
            own_credential = mk is not None and mk.tier in ("tool", "credential")
            as_object = mk is not None and call_object_writer.selected(mk.endpoint_id)
            cache_scopes = archive.scope_tags(
                archive.sharing(catalog_store.load().by_id.get(mk.endpoint_id) if mk else None,
                                own_credential=own_credential),
                caller.org_id, secrets) if mk is not None else [""]
            if mk is not None:
                cache_diagnostics["cache_sharing"] = archive.sharing(
                    catalog_store.load().by_id.get(mk.endpoint_id), own_credential=own_credential)
            # A probe must reach the vendor: an archived answer proves nothing about capacity.
            if (mk is not None and mk.probe_lock_id is None and archive.serving()
                    and not archive_opted_out and not _only_submits(mk)
                    and ((mk.metered and not mk.streamable_free_result) or own_key_cacheable)):
                lookup_started = time.monotonic()
                try:
                    served = await archive.lookup(
                        method=request.method, endpoint_id=mk.endpoint_id,
                        url=archive.key_url(upstream_url,
                                            list(request.query_params.multi_items()),
                                            drop_params or set()),
                        caller_body=caller_body, request_headers=request.headers,
                        max_age=request.context.input.options.max_age, cohort=str(audit_org_id), diagnostics=cache_diagnostics,
                        org_id=caller.org_id, price_repeat=mk.metered, scopes=cache_scopes)
                    if served is not None and _hands_over_job(mk, served["body"]):
                        served = None  # another caller's job id, which this one could not read
                        cache_diagnostics["cache_outcome"] = "unfinished_job"
                except Exception:  # noqa: BLE001 — lookup swallows internally; this catches even a
                    served = None  # fault in its own plumbing. Cache trouble must cost a vendor
                    #              call, never a 500.
                    cache_diagnostics["cache_outcome"] = "lookup_error"
                finally:
                    cache_diagnostics["cache_lookup_ms"] = round(
                        (time.monotonic() - lookup_started) * 1000, 3)
            if served is not None:
                await _admit_org_endpoint(request, mk.endpoint_id)
                body = served["body"]
                if echoes:
                    answer_masks = answer_mask(tool, secrets, provider=mk.provider)
                    body = answer_masks.answer(body)
                if answer_checked and 200 <= served["status_code"] < 300:
                    # The list changes: a stored answer is checked each time it is served, and a
                    # refusal releases the hold here, never falling through to the provider.
                    cut = await _check_answer(body, served.get("media_type") or "")
                    if cut is not None and not mk.metered:
                        body = cut.body
                served_hit = True
                served_repeat = bool(served.get("repeat_for_org"))
                served_headers = served.get("reported_headers")
                cache_diagnostics["cache_price"] = (
                    "free" if not mk.metered else "repeat" if served_repeat else "full")
                request.context.cached = served_hit
                request.context.reached_provider = True
                archive_key_hash, archive_content_hash = served["key_hash"], served["content_hash"]
                response = _served_response(served, body)
            else:
                if (mk is not None and mk.tier in ("tool", "credential") and not mk.metered
                        and not mk.free_owned_poll and not request.context.input.routed_child):
                    own_credit_key = own_key_credit.key_for(
                        caller.org_id, mk.endpoint_id,
                        [getattr(s, "id", None) for s in secrets.values()])
                if (held := await own_key_credit.read(own_credit_key)) is not None:
                    raise GatewayFailed(
                        "own_key_out_of_credit", status_code=402,
                        detail=own_key_credit.refusal(
                            held, provider=mk.provider, endpoint_id=mk.endpoint_id),
                        retry_after_s=held.retry_after_s())
                share_pool, cap = (capacity_view.concurrency_pool(
                    mk.provider, mk.endpoint_id, keyslots.capacity_slot(mk.key_slot))
                                   if platform_tier else ("", 0))
                if cap and (wait_s := get_settings().fair_share_wait_s) > 0:
                    # Fair share (domain/capacity/fair_share.py): every team shares this account's
                    # places; a full provider hands the next free place to the team with the fewest
                    # calls in progress. Held until the answer is read, released on every path below.
                    try:
                        # Each of treg's accounts has its own places (`keyslots.capacity_key`).
                        share_slot = await fair_share.acquire(
                            keyslots.capacity_key(share_pool, mk.key_slot), caller.org_id, cap,
                            max_wait_s=wait_s,
                            team_ceiling_percent=get_settings().fair_share_team_ceiling_percent)
                    except ShareBusy as busy:
                        raise GatewayFailed("share_busy", status_code=429, detail={
                            "error": "share_busy", "provider": mk.provider,
                            "endpoint_id": mk.endpoint_id, "active": busy.active,
                            "retry_after_s": RETRY_AFTER_SHARE_S,
                            "message": (
                                f"your team holds its largest share of {mk.provider}'s places; "
                                f"not charged, try again shortly" if busy.reason == "team_ceiling"
                                else f"{mk.provider} is fully used"
                                + (f" and your team already has {busy.active} calls in "
                                   f"progress on it" if busy.active else "")
                                + f"; not charged, try again in {RETRY_AFTER_SHARE_S} s")},
                            retry_after_s=RETRY_AFTER_SHARE_S) from None
                    if share_slot.waited_ms:
                        smoothed.append(f"share_wait={share_slot.waited_ms}")
                if mk is not None:
                    try:
                        inflight_slot = upstream_inflight.acquire(
                            mk.provider, get_settings().upstream_inflight_cap,
                            get_settings().upstream_inflight_mode)
                    except UpstreamBusy as busy:
                        raise _upstream_busy(
                            f"{mk.provider} already has {busy.active} calls in flight here",
                            mk.provider) from None
                rate_seen = None

                async def admit_outbound():
                    nonlocal sent, rate_seen
                    if platform_tier:
                        rate_seen = await rate_observe.observe(mk.provider, rl)
                        if _rate_refuses(mk, rate_seen):
                            refused, rate_seen = rate_seen, None
                            rate_observe.record(refused, "refused")
                            provider_limiter.refund(*rl)
                            raise _provider_rate_limited(mk, refused)
                    if mk is not None:
                        try:
                            await _admit_org_endpoint(request, mk.endpoint_id)
                        except BaseException:
                            if rate_seen is not None:
                                rate_observe.release(rate_seen)
                                provider_limiter.refund(*rl)
                            rate_seen = None
                            raise
                    sent = True

                relay_options = {}
                if ((mk is not None and _quota_targets(request, mk.endpoint_id))
                        or (platform_tier and rl is not None and rate_observe.enabled())):
                    relay_options["before_outbound"] = admit_outbound
                else:
                    await admit_outbound()
                force_identity = mk is not None and (
                    on_treg_key or own_key_archivable or gives_end_user_job or bool(issued_token))
                # A provider compresses its error with whatever the caller offered; the credential
                # scan reads only gzip and deflate, and replaces an error it cannot read whole.
                if not force_identity and (
                        answer_checked or _safe_secret_renderings(tool, secrets) != []):
                    upstream_request = dataclasses.replace(
                        upstream_request, raw_headers=readable_encodings_only(
                            upstream_request.raw_headers, READABLE_ENCODINGS))
                upstream_started = _now_ms()
                reached = relay_module.ON_SEND.set(_reached_provider(request.context))
                wrote = relay_module.ON_WRITE.set(_dispatched(request.context))
                try:
                    response = await relay(
                        upstream_request,
                        upstream_url, tool, secrets, upstream_client,
                        drop_params=drop_params or None,
                        force_identity=force_identity,
                        **relay_options,
                    )
                    if 400 <= response.status < 500:
                        request.context.refusals.add(response.status)
                finally:
                    relay_module.ON_SEND.reset(reached)
                    relay_module.ON_WRITE.reset(wrote)
                    rate_observe.record(rate_seen, response.status if response is not None else None)
                if issued_token:
                    response = await _without_issued_tokens(response, issued_token)
                upstream_ms = _now_ms() - upstream_started
            # Enforce mode reads a people row's free result download whole, to check it.
            streaming_free_result = (mk is not None and mk.streamable_free_result and not answer_checked
                                     and request.method == "GET" and 200 <= response.status < 300)
            if (served is None and answer_checked and not on_treg_key
                    and not streaming_free_result and 200 <= response.status < 300):
                # Enforce mode on a team's own key or tool: read whole, up to the settlement bound,
                # and checked before the caller gets a byte. The archive never records a cut answer.
                response, whole = await _read_whole_if_small(response, _PLATFORM_BODY_MAX)
                if whole is None:
                    await response.close()
                    raise suppression_answer.unreadable(own_key=True)
                try:
                    cut = await _check_answer(whole, _response_header(response, "content-type"),
                                              _response_header(response, "content-encoding"))
                except CallFailure:
                    await response.close()
                    raise
                if cut is not None:
                    response = _with_body(response, cut.body)
            if (served is None and mk is not None and (mk.metered or mk.free_owned_poll)
                    and not streaming_free_result):
                # Settlement reads the body; owned free polls also need it to learn result ownership.
                # A failure while draining remains an upstream failure on either path. An endpoint
                # that inlines media declares `spooled_response`: its 2xx goes to disk and `body`
                # is only the usage evidence from here on.
                read_started = _now_ms()
                response, body, spooled_bytes = await _read_evidence(mk, response)
                upstream_ms = (upstream_ms or 0) + _now_ms() - read_started
                if (platform_tier and response.status == 429 and _idempotent_read(request)
                        and (retry_s := _burst_retry_after(mk.provider, response, body)) is not None):
                    # Half two: ONE bounded wait on the provider's own `retry-after`, then the identical
                    # request again on the same hold — idempotent reads only, only when the provider
                    # said when, never on 401/402/5xx (the "no retries" rule stands for those).
                    await asyncio.sleep(retry_s)
                    retry_seen = await rate_observe.observe(mk.provider, rl)
                    if _rate_refuses(mk, retry_seen):
                        rate_observe.record(retry_seen, "refused")
                    else:
                        await response.close()
                        retry_started = _now_ms()
                        retry_response = None
                        try:
                            retry_response = await relay(
                                upstream_request, upstream_url, tool, secrets, upstream_client,
                                drop_params=drop_params or None, force_identity=True)
                            if 400 <= retry_response.status < 500:
                                request.context.refusals.add(retry_response.status)
                        finally:
                            rate_observe.record(retry_seen, retry_response.status
                                                if retry_response is not None else None)
                        response, body, spooled_bytes = await _read_evidence(mk, retry_response)
                        upstream_ms += _now_ms() - retry_started
                        smoothed.append("retry=1")
                if answer_checked and 200 <= response.status < 300:
                    if spooled_bytes is not None:
                        raise suppression_answer.unreadable(own_key=not mk.metered)
                    try:
                        cut = await _check_answer(body, _response_header(response, "content-type"),
                                                  _response_header(response, "content-encoding"))
                    except CallFailure as exc:
                        raise await _job_result_withheld(mk, caller.org_id, exc) from None
                job = _job_hold(request.context, mk)
                if job is not None and 200 <= response.status < 300:
                    # A routed child's task: its routed call settles or releases it at the end.
                    job.charge_micro = await async_task_app.terminal_charge(
                        mk.async_owner_call_id, response.status, body)
                    if job.charge_micro is not None:
                        job.terminal = (response.status, body, cut.body if cut is not None else None,
                                        caller.org.archive_opt_out_at is None)
                elif mk.async_owner_call_id and 200 <= response.status < 300:
                    try:
                        await async_task_app.observe_owned_poll(
                            mk.async_owner_call_id, response.status, body,
                            answers_allowed=caller.org.archive_opt_out_at is None,
                            kept=cut.body if cut is not None else None)
                    except Exception:
                        logging.getLogger("treg.asynctasks").warning(
                            "could not finalize owned poll for %s; worker will retry",
                            mk.async_owner_call_id, exc_info=True)
                if mk.resource_ownership and 200 <= response.status < 300:
                    try:
                        await async_task_app.remember_platform_resources(
                            caller.org_id, mk.provider, call_ref, mk.resource_ownership, body,
                            tags=meta.tags, key_slot=mk.key_slot)
                    except Exception:
                        logging.getLogger("treg.asynctasks").warning(
                            "could not persist async resource ownership for %s", call_ref,
                            exc_info=True)
                if mk.managed_resource:
                    await _apply_managed_resource_result(
                        mk, caller=caller, call_ref=call_ref, status=response.status,
                        response_body=body, request_body=caller_body,
                        request_headers=request.headers, query=request.query_params,
                        secrets=secrets, upstream_client=upstream_client,
                    )
                # The archive's recorder (docs/context/architecture/archive.md): the body is already
                # in memory here for the settle, so observing it costs nothing on-request. Metered
                # 2xx only — gate 3 of eligibility is exactly 'this fact, at this line'. Off unless
                # TREG_ARCHIVE_MODE says otherwise; record() is fire-and-forget and never raises.
                # `own_credential` here means billed OAuth: the org's token, treg's bill.
                if (mk.metered and archive.recording() and not archive_opted_out
                        and not mk.streamable_free_result
                        and 200 <= response.status < 300 and cut is None
                        and spooled_bytes is None and not _unfinished_submission(mk, body)
                        and catalog_results.fails_expect(mk.endpoint_id, body) is None
                        and not (own_credential and _echoes_own_credential(tool, secrets, body))
                        and not _account_out_2xx(mk, response, body)):
                    _archive_answer(
                        answer_masks.answer(body, _response_header(response, "content-encoding")),
                        origin_org_id=caller.org_id if own_credential else None)
            elif (served is None and own_key_archivable and 200 <= response.status < 300
                  and cut is None and _identity_encoded(response)):
                # An own-key answer: read whole when it fits the archive's cap (bounded, before
                # headers go out), else stream it untouched and record nothing. The team is the
                # snapshot's origin — the archive decides who else it may serve.
                response, whole = await _read_whole_if_small(
                    response, get_settings().archive_max_body_bytes)
                task_answer, task_answer_read = whole, True
                if (whole is not None and not _echoes_own_credential(tool, secrets, whole)
                        and not _unfinished_submission(mk, whole)):
                    body = whole
                    _archive_answer(body, origin_org_id=caller.org_id)
                if whole is not None:
                    response, task_answer = _mask_answer(response, whole, answer_masks)
            elif served is None and own_key_masked and 200 <= response.status < 300:
                response, whole = await _read_whole_if_small(response, max(
                    get_settings().archive_max_body_bytes,
                    _TASK_ANSWER_MAX if _names_task(mk, call_ref) else 0))
                if whole is not None:
                    response, task_answer = _mask_answer(response, whole, answer_masks)
                    task_answer_read = True
            elif response.status >= 400:
                # A provider can echo the injected credential anywhere in an error body, so the
                # caller receives only a body scanned whole (bounded). One too large to scan streams
                # untouched only when nothing was injected; otherwise it is replaced, never a prefix.
                response, whole = await _read_whole_if_small(response, _ERROR_SCAN_MAX)
                if whole is not None:
                    response, body = _redact_error_body(response, whole, tool, secrets)
                elif _safe_secret_renderings(tool, secrets) != []:
                    body = UNSCANNABLE_ERROR_BODY
                    response = _with_body(response, body)
                else:
                    response, body = await _peek_stream_head(response, _ERROR_BODY_SLICE)
            if (not task_answer_read and _names_task(mk, call_ref) and not mk.metered
                    and not mk.free_owned_poll and 200 <= response.status < 300):
                response, task_answer = await _read_whole_if_small(response, _TASK_ANSWER_MAX)
                if task_answer is not None:
                    response, task_answer = _mask_answer(response, task_answer, answer_masks)
            if (gives_end_user_job and 200 <= response.status < 300
                    and spooled_bytes is None and not streaming_free_result):
                response = await _remember_end_user_jobs(mk, caller.org_id, end_user[0], response)
        except GatewayFailed:
            raise
        except httpx.RequestError as exc:  # upstream down/timeout is a gateway fault, not treg's 500
            # ON_SEND fires before httpx takes a pool slot, so a pool timeout never left.
            never_left = isinstance(exc, httpx.PoolTimeout)
            raise _gateway_request_failure(exc) from exc
        finally:
            share_slot.release()
            if inflight_slot is not None:
                inflight_slot.release()
    except asyncio.CancelledError:
        await _finish_cancelled_call(request, mk, call_ref, response, sent=sent)
        raise
    except CallFailure as exc:
        # The provider never produced a billable answer (our own error, a failed injection, an
        # unreachable upstream) → return the hold in full, regardless of the endpoint's billing type.
        metered = mk is not None and mk.metered
        free_poll = mk is not None and mk.free_owned_poll
        if metered:
            try:
                request.context.finalization = FinalizationState.FINALIZING
                await _platform_settle(
                    mk, None, reason=f"call_failed_{exc.status_code}",
                    finalized=lambda: setattr(
                        request.context, "finalization", FinalizationState.FINALIZED))
            except asyncio.CancelledError:
                await _finish_cancelled_call(request, mk, call_ref, response)
                raise
        if metered or free_poll:
            # The shared exception handler builds the response and adds this zero-cost result.
            request.state.call_cost_micro = 0
        if exc.kind in suppression_answer.REFUSALS:
            # The answer was withheld whole: nothing of it is kept, and the hold went back above.
            _audit(exc.status_code, charged_micro=0 if metered else None,
                   refused_by=_refusal_kind(exc.status_code), duration_ms=_now_ms() - started,
                   failure=exc, error_response=f"treg: {exc.kind}", forget_request=True)
            if metered:
                await suppression_paid.note(caller.org_id, mk.endpoint_id, mk.params_hash,
                                            remember=exc.kind == "opted_out_answer")
            raise
        if exc.kind == "provider_rate_limited" and sponsored is None:
            rate_refusal = exc
            return await _serve_overflow_instead(
                status=429, note="treg: provider rate window full", force_trigger="burst",
                refusal=lambda: rate_refusal, keep_refusal=True)
        # No provider body exists on this branch. treg's own detail is the explanation instead, and
        # it is the one worth keeping: this branch carries refresh, timeout, injection and SSRF 502s.
        _renderings = _safe_secret_renderings(tool, secrets)
        _audit(exc.status_code, charged_micro=0 if metered or free_poll else None,
               refused_by="policy" if exc.kind in routed._QUOTA_REFUSALS
               else "capacity" if exc.kind == "share_busy"
               else "own_credit" if exc.kind == "own_key_out_of_credit" else None,
               duration_ms=_now_ms() - started, answered=False, failure=exc,
               error_request=(
                   _ERROR_MASKING_FAILED if _renderings is None else
                   _caller_request_snippet(
                       request.query_params.items,
                       request.headers.get("content-type", ""),
                       tool, caller_body, _renderings)),
               error_response=(
                   _ERROR_MASKING_FAILED if _renderings is None else
                   _redact_snippet(f"treg: {exc.detail}", _renderings, _ERROR_RESPONSE_MAX)))
        if (exc.kind == "own_key_out_of_credit"
                and _own_key_fallback_due(request, mk, exc.status_code, caller_body_read,
                                          account_out=True)
                and (fallback := await _own_key_fallback(
                    request, mk, exc.status_code, caller_body, upstream_client, idem_key))
                is not None):
            return fallback
        raise
    except Exception:
        # The reaper would eventually return this hold anyway; returning it now means a bug in the call
        # path can't make a funded org look broke until it runs.
        if mk is not None and mk.metered:
            try:
                request.context.finalization = FinalizationState.FINALIZING
                await _platform_settle(
                    mk, None, reason="call_crashed",
                    finalized=lambda: setattr(
                        request.context, "finalization", FinalizationState.FINALIZED))
            except asyncio.CancelledError:
                await _finish_cancelled_call(request, mk, call_ref, response)
                raise
        raise
    duration_ms = _now_ms() - started
    # First successful call. The common case — an org that already has one — is an in-memory check
    # against `caller.org` (freshly loaded this request by require_member): zero DB cost on a path
    # that runs on every proxied call. Only an org's actual first call touches the database, and it
    # does so via _record_first_call's own session, never the request's `db` (which _platform_settle,
    # right below, is about to settle/release — see its docstring for why that session is off-limits).
    if (200 <= response.status < 400 and caller.org_id and caller.org.first_call_at is None
            and sponsored is None):
        try:
            await _record_first_call(caller.org_id)
        except asyncio.CancelledError:
            await _finish_cancelled_call(request, mk, call_ref, response)
            raise
    if mk is not None and mk.metered:
        # A submission is deferred only when the provider actually accepted it: a 2xx whose
        # envelope fails the endpoint's `expect` rule (MiniMax answers HTTP 200 with
        # base_resp.status_code 2013 for a bad parameter) is a failure and releases now.
        deferred, rejected = submission_state(mk, response.status, body)
        account_out_2xx = _account_out_2xx(mk, response, body)
        try:
            request.context.finalization = FinalizationState.FINALIZING
            if deferred:
                try:
                    # Enforce mode: a routed child's task is closed by its routed call, which
                    # releases it when the call fails (an opted-out answer included).
                    routed_job = (request.context.deferred_settles is not None
                                  and suppression_answer.enforce_mode())
                    charged = await async_task_app.defer_submission(
                        mk, body, caller.org_id, tags=meta.tags, routed=routed_job,
                        submission_charge_micro=_observed_cost_micro(
                            mk, body, httpx.Headers(response.raw_headers)))
                    observed = None
                    if routed_job:
                        request.context.deferred_settles.append(async_task_app.JobHold(call_ref))
                    request.context.finalization = FinalizationState.FINALIZED
                except Exception as exc:
                    # treg could not record the task, so nobody will ever observe its outcome.
                    # The platform absorbs that: release the hold (status None = never a charge)
                    # and alert. Charging the basis here would bill a customer for treg's own
                    # failure; the doctrine is the same as the 24-hour deadline's.
                    logging.getLogger("treg.asynctasks").error(
                        "ASYNC TASK NOT RECORDED: call %s on %s accepted upstream but the pending "
                        "row failed to persist; hold released, platform absorbs the charge: %s",
                        call_ref, mk.endpoint_id, exc, exc_info=True)
                    charged, observed = await _platform_settle(
                        mk, None, body, reason="async_task_not_recorded",
                        finalized=lambda: setattr(
                            request.context, "finalization", FinalizationState.FINALIZED),
                    )
                    deferred = False
            elif rejected:
                # An async endpoint answered 2xx with no accepted task to track (an error
                # envelope, a WAF page, a changed schema): nothing to poll. Closed now, not parked
                # for 24 hours, at what the provider reported charging or the row declares for
                # a useful non-deferred answer, else zero. A batch whose first task was refused
                # can still carry accepted, billed tasks the caller owns.
                reported = rejected_submission_charge_micro(
                    mk, body, httpx.Headers(response.raw_headers))
                logging.getLogger("treg.asynctasks").warning(
                    "call %s on %s: 2xx but not an accepted submission (%s); settled at %s",
                    call_ref, mk.endpoint_id, rejected, reported or 0)
                charged, observed = await _platform_settle(
                    mk, response.status, body, observed_override=reported or 0, reason=rejected,
                    finalized=lambda: setattr(
                        request.context, "finalization", FinalizationState.FINALIZED),
                )
            else:
                charged, observed = await _platform_settle(
                    mk, response.status, body, headers=httpx.Headers(response.raw_headers),
                    observed_override=(0 if streaming_free_result or mk.streamable_free_result else
                                       answered_submission_charge_micro(
                                           mk, response.status, body,
                                           httpx.Headers(response.raw_headers))),
                    # The archived question this charge is for (live or hit), so the settle can
                    # mark the team as having paid for it; and whether this hit is a repeat. Only
                    # for a question that CAN be served: `record()` hands back a hash for every
                    # metered 2xx (the phase-0 statistics count actions and forbidden providers
                    # too), and a mark for an answer that can never be a hit is a wasted write on
                    # the money path: an endpoint off the serving allowlist is never a hit. A
                    # recording the recorder shed is marked anyway: the key's timestamps did not
                    # move, and the mark is then retention's only sign the question was just paid
                    # for, which keeps an older identical answer this call's result points at.
                    archive_use=((caller.org_id, archive_key_hash)
                                 if archive_key_hash and not as_object and 200 <= response.status < 300
                                 and (recording_shed or archive.markable(
                                     catalog_store.load().by_id.get(mk.endpoint_id),
                                     mk.endpoint_id))
                                 else None),
                    cached_hit=served_hit, cached_repeat=served_repeat,
                    cached_headers=served_headers,
                    # `provider_failed_`, not `call_failed_`: the latter is the branch above, where treg
                    # never got an answer (timeout, SSRF refusal, a failed oauth refresh). Both release a
                    # 502 the same way, so a shared prefix would make the two indistinguishable in the
                    # journal once the error evidence expires - and they need different fixes.
                    reason=(f"provider_failed_{response.status}" if response.status >= 500 else ""),
                    finalized=lambda: setattr(
                        request.context, "finalization", FinalizationState.FINALIZED),
                )
        except asyncio.CancelledError:
            await _finish_cancelled_call(request, mk, call_ref, response)
            raise
        if spooled_bytes is not None and charged > 0:
            # Cancellation can no longer release this label: a charge has already committed.
            request.state.idem_claim = None
        capacity_signal = None
        if response.status >= 400 or account_out_2xx:
            # Did the provider just say OUR account is out? Mark it for the next caller. After the
            # settle on purpose: the hold is closed, no connection is held.
            try:
                capacity_signal = await _note_capacity_signal(
                    mk, response.status, httpx.Headers(response.raw_headers), body)
            except asyncio.CancelledError:
                await _finish_cancelled_call(request, mk, call_ref, response)
                raise
        elif response.status < 300:  # a 2xx that says the account is out is no recovery
            try:
                await _note_capacity_recovery(mk)
            except asyncio.CancelledError:
                await _finish_cancelled_call(request, mk, call_ref, response)
                raise
        # A relayed non-2xx arrives HERE, as a Response — the vendor's own status is never raised
        # (see _refusal_kind). So this is where the provider's own explanation is captured, and the
        # only place it exists: nothing downstream keeps the body.
        err_request = err_response = None
        if response.status >= 400 or account_out_2xx:
            response, body = _without_private_error(mk, response, body)
            _renderings = _safe_secret_renderings(tool, secrets)
            if _renderings is None:
                err_request = err_response = _ERROR_MASKING_FAILED
            else:
                err_request = _caller_request_snippet(
                    request.query_params.items,
                    request.headers.get("content-type", ""),
                    tool, caller_body, _renderings)
                err_response = _error_response_evidence(
                    response.raw_headers, body, _renderings)
        platform_failed = (response.status >= 400 or account_out_2xx) and mk.tier == "platform"
        may_overflow = platform_failed and not mk.sponsored
        from ...domain.catalog.results import FAILED as FAILED_OUTCOME
        from ...domain.catalog.results import classify, judged_outcome, verdict
        from ...domain.catalog.routing import health as health_rules

        # The submission is only a task ticket. Its contact verdict is learned from the
        # terminal poll and copied onto this same CallRecord by the async finalizer.
        result = classify(mk.endpoint_id, response.status, body) if not deferred else None
        # A declaration judges a whole answer only: a spooled 2xx keeps only its usage evidence
        # here and a free result streams unread.
        partial = 200 <= response.status < 300 and (spooled_bytes is not None or streaming_free_result)
        judged = (judged_outcome(mk.endpoint_id, response.status, body,
                                 routed_child=request.context.input.routed_child)
                  if not deferred and not partial else None)
        if (judged is None and mk.tier == "platform" and capacity_signal is None
                and health_rules.key_refused(mk.provider, response.status, body)):
            judged = FAILED_OUTCOME
        _result_diagnostics(result)
        if not deferred and spooled_bytes is None and not served_hit and 200 <= response.status < 300:
            provider_cost = reported_charge.provider_cost_micro(
                catalog_store.load().by_id.get(mk.endpoint_id), body)
            observed = observed if provider_cost is None else provider_cost
        pending = _audit(response.status, observed_micro=observed,
                         charged_micro=None if deferred else charged,
                         duration_ms=duration_ms,
                         response_bytes=(None if streaming_free_result else spooled_bytes
                                         if spooled_bytes is not None else len(body)),
                         hit=result.hit if result else None,
                         verdict=verdict(mk.endpoint_id, response.status, body) if not deferred else None,
                         outcome=judged,
                         capacity_signal=capacity_signal, error_request=err_request, error_response=err_response,
                         defer_analytics=may_overflow, async_submission=deferred,
                         answer_body=None if deferred or spooled_bytes is not None or cut is not None else body,
                         provider_error=(body, response.raw_headers) if response.status >= 400 else None)
        served_via = ""
        overflow_removed = 0
        if may_overflow:
            if mk.max_cost_micro is not None:
                mk.max_cost_micro = max(0, mk.max_cost_micro - charged)
            # Overflow: the primary attempt is settled ($0) and audited above; a child cycle may now
            # serve the SAME endpoint through an aggregator. Off by default; shadow mode returns the
            # vendor's answer regardless. The event waits for the verdict.
            try:
                outcome = await overflow_cycle.maybe_overflow(
                    mk=mk, caller=caller, meta=meta, call_ref=call_ref, status=response.status,
                    headers=httpx.Headers(response.raw_headers), body=body, method=request.method,
                    query_items=request.query_params.multi_items(), caller_body=caller_body,
                    client=upstream_client, audit_client=_client_name(request))
            except asyncio.CancelledError:
                _capture(pending)
                # The child hold, if the parent one was already released, still belongs
                # to this caller. Require that identity before the refund session.
                await _finish_cancelled_call(
                    request, mk, call_ref, response,
                    trusted_org_id=_required_caller_org(caller))
                raise
            except CallFailure as exc:  # the child's own reservation refusal
                if exc.kind == "route_max_cost" and charged:
                    # Keep the paid direct answer and its charge visible to the outer router.
                    # A refused overflow reservation adds nothing to that completed attempt.
                    outcome = None
                else:
                    _capture(_child_refusal(pending, exc))
                    request.state.call_cost_micro = 0
                    raise
            if outcome is not None and outcome.failure is not None:
                _capture(pending)
                kept = charged if outcome.withheld and mk.deferred is None else 0
                request.state.call_cost_micro = kept
                raise suppression_answer.charged_before(outcome.failure) if kept else outcome.failure
            if outcome is not None and outcome.served and outcome.response is not None:
                await response.close()
                response, body, charged = outcome.response, outcome.body, charged + outcome.charged_micro
                served_via = f"overflow:{outcome.aggregator}"
                overflow_removed = outcome.removed
                _capture(_overflow_event(pending, outcome, charged))
            else:
                _capture(pending)  # the vendor's own answer stands
        if platform_failed and not served_via and not charged and not mk.sponsored_charge_micro \
                and capacity_signal in capacity_signatures.EXHAUSTING_KINDS:
            # treg's own account is out of money or out of its period allowance. The provider's
            # answer (a 2xx with the error inside, a 401 that reads as the caller's key) stays in
            # the call's error evidence; the caller gets treg's typed refusal, uncharged.
            await response.close()
            request.state.call_cost_micro = 0
            from .resolve import _provider_capacity_unavailable
            raise _provider_capacity_unavailable(
                _catalog_endpoint_for(mk.endpoint_id) or {"id": mk.endpoint_id},
                mk.provider, capacity_view.exhausted_until(
                    mk.provider, mk.endpoint_id, keyslots.capacity_slot(mk.key_slot),
                    metered=capacity_marks.spends_balance(mk.cost_type)))
        if cut is not None and not served_via:
            # Settlement, classification and the audit read the provider's own answer; the
            # caller, the replay store and the task record get it without the opted-out rows.
            response, body = _with_body(response, cut.body), cut.body
        # Mask credentials echoed in the body after settlement and capacity processing (which
        # need the original body) but before the body reaches the caller or the replay store.
        if response.status >= 400 and spooled_bytes is None:
            response, body = _redact_error_body(response, body, tool, secrets)
        elif spooled_bytes is None and not streaming_free_result:
            response, body = _mask_answer(response, body, answer_masks)
        # From here `body` is the answer as the caller receives it: the replay store and the task
        # record hold those bytes. `answer` is that answer before the reported-charge strip, for
        # the outcome headers below.
        answer = body
        if spooled_bytes is None and not streaming_free_result:
            response, body = _without_reported_charge(request, mk, response, body)
        request.context.settled_free = mk.settled_free
        upstream_failed = (catalog_results.fails_expect(mk.endpoint_id, answer)
                           if (not served_via and 200 <= response.status < 300
                               and spooled_bytes is None and not deferred) else None)
        size = spooled_bytes if spooled_bytes is not None else len(body)
        exact_copy = await _offer_answer_copy(
            request.context, mk, response, body, size, charged=charged, keyed=bool(idem_key),
            end_user_connection=on_end_user, streaming=streaming_free_result,
            failed=bool(deferred or rejected or served_via or account_out_2xx or upstream_failed
                        or (not streaming_free_result and result and result.state == "error")
                        or (spooled_bytes is not None and (not body or mk.echoes_credential))))
        if idem_key:
            # Here, and not earlier: this is the first point where BOTH the response and what it
            # actually cost are known, and a replay has to hand back the real charge rather than the
            # estimate that was reserved.
            try:
                paid_spool = spooled_bytes is not None and charged > 0
                has_copy = exact_copy
                receipt = _store_idempotent(
                    idem_key, caller, status_code=response.status, body=body,
                    media_type=_response_header(response, "content-type"), charged_micro=charged,
                    metered=(not streaming_free_result and not mk.streamable_free_result
                             and (spooled_bytes is None or paid_spool)),
                    answer_copy=has_copy and (paid_spool or size > get_settings().archive_max_body_bytes),
                    call_ref=call_ref, response_retention_forbidden=_retention_forbidden() or (paid_spool and not has_copy),
                    free_failure=_settled_free_failure(request.context, upstream_failed, charged))
                if paid_spool:
                    await _compensate(receipt)
                else:
                    await receipt
            except asyncio.CancelledError:
                await _finish_cancelled_call(request, mk, call_ref, response)
                raise
            request.state.idem_claim = None      # dealt with; nothing left to release
            if cut is not None and cut.removed and not served_via:
                await suppression_answer.remember_removed(call_ref, cut.removed)
            elif overflow_removed:
                await suppression_answer.remember_removed(call_ref, overflow_removed)
        if (_names_task(mk, call_ref) and 200 <= response.status < 300 and spooled_bytes is None
                and not streaming_free_result and not served_via):
            accepted, pending = _pending_submission(mk, body)
            request.context.submission_pending = pending
            try:
                await _remember_task(mk, caller.org_id, meta.tags, call_ref, body, accepted=accepted)
            except asyncio.CancelledError:
                await _finish_cancelled_call(request, mk, call_ref, response)
                raise
        # Tell the caller what the call actually cost (llms.txt and skill.md tell an agent to report
        # it). Set only on a METERED call: a team's own key is never charged, and a `0` there would
        # read as "free" rather than "not applicable".
        _set_response_header(response, "X-Treg-Cost-Micro", str(charged))
        # Direct deferred async calls keep X-Treg-Cost-Micro for CLI/HTTP callers and also emit
        # X-Treg-Reserved-Micro (matching routed pending) so clients can distinguish a hold from a charge.
        _set_response_header(response, "X-Treg-Reserved-Micro", str(charged) if (deferred and not served_via) else None)
        _set_response_header(response, "X-Treg-Call-Id", call_ref)
        empty = (not served_via and not deferred and not partial and spooled_bytes is None
                 and result is not None and result.hit is False)
        _set_response_header(response, "X-Treg-Result-State", "empty" if empty else None)
        request.context.result_error = (
            not served_via and not deferred and not partial
            and 200 <= response.status < 300
            and result is not None and result.state == "error"
        )
        if cut is not None and cut.removed and not served_via:
            _set_response_header(response, suppression_answer.HEADER, str(cut.removed))
        elif overflow_removed:
            _set_response_header(response, suppression_answer.HEADER, str(overflow_removed))
        if not served_via and spooled_bytes is None:
            _note_review_refusal(response, secrets, body, charged, mk.endpoint_id)
        if served_via:
            _set_response_header(response, "X-Treg-Served-Via", served_via)
        elif upstream_failed:
            # The provider answered 2xx but its own success rule says the request failed (a
            # DataForSEO task status other than 20000). The body is relayed as any 2xx is and the
            # charge is what the provider reported; this header is how the caller learns it.
            _set_response_header(response, "X-Treg-Upstream-Failed", upstream_failed)
        if smoothed:
            _set_response_header(response, "X-Treg-Smoothed", " ".join(smoothed))
        if not served_via:
            _answered(None if streaming_free_result or spooled_bytes is not None else body)
        return response
    # Fire-and-forget audit - does not block the streaming response. A failed unmetered
    # call has already yielded just enough response bytes to retain redacted evidence; successes
    # still take the untouched streaming path.
    err_request = err_response = None
    if response.status >= 400:
        if mk is not None and mk.free_owned_poll:
            response, body = _without_private_error(mk, response, body)
        _renderings = _safe_secret_renderings(tool, secrets)
        if _renderings is None:
            err_request = err_response = _ERROR_MASKING_FAILED
        else:
            err_request = _caller_request_snippet(
                request.query_params.items,
                request.headers.get("content-type", ""),
                tool, caller_body, _renderings)
            err_response = _error_response_evidence(response.raw_headers, body, _renderings)
    if own_credit_key is not None:
        out_of_credit, answer_text = _own_key_credit_answer(mk, response, body)
        await own_key_credit.observe(own_credit_key, out_of_credit=out_of_credit,
                                     status=response.status, answer_text=answer_text)
    free_poll = mk is not None and mk.free_owned_poll
    _audit(response.status, duration_ms=duration_ms,
           charged_micro=0 if free_poll else None,
           response_bytes=len(body) if free_poll else None,
           error_request=err_request, error_response=err_response,
           provider_error=(body, response.raw_headers) if response.status >= 400 else None)
    if (response.status >= 400
            and _own_key_fallback_due(request, mk, response.status, caller_body_read,
                                      account_out=_own_key_account_out(mk, response, body))
            and (fallback := await _own_key_fallback(
                request, mk, response.status, caller_body, upstream_client, idem_key,
                own_response=response)) is not None):
        await response.close()
        return fallback
    if free_poll and cut is not None:
        response, body = _with_body(response, cut.body), cut.body
    if free_poll:
        response, body = (_redact_error_body(response, body, tool, secrets)
                          if response.status >= 400 else _mask_answer(response, body, answer_masks))
        response, body = _without_reported_charge(request, mk, response, body)
    if idem_key:
        # An own-key call is not charged by treg, but a provider that forbids retaining responses
        # may still bill its owner. Keep a body-free receipt so the same key cannot repeat it.
        try:
            await _store_idempotent(idem_key, caller, status_code=response.status, body=b"",
                                    media_type="", charged_micro=0, metered=False,
                                    call_ref=call_ref,
                                    response_retention_forbidden=_retention_forbidden())
        except asyncio.CancelledError:
            await _finish_cancelled_call(request, mk, call_ref, response)
            raise
        request.state.idem_claim = None
    if task_answer is not None and _names_task(mk, call_ref) and 200 <= response.status < 300:
        identity = _decompress_for_scan(task_answer, _response_header(response, "content-encoding") or "")
        if identity is not None:
            accepted, pending = _pending_submission(mk, identity)
            request.context.submission_pending = pending
            try:
                await _remember_task(mk, caller.org_id, meta.tags, call_ref, identity, accepted=accepted)
            except asyncio.CancelledError:
                await _finish_cancelled_call(request, mk, call_ref, response)
                raise
    _set_response_header(response, "X-Treg-Call-Id", call_ref)
    _set_response_header(response, "X-Treg-Result-State", None)
    _set_response_header(response, "X-Treg-Reserved-Micro", None)
    if cut is not None and cut.removed:
        _set_response_header(response, suppression_answer.HEADER, str(cut.removed))
    _note_review_refusal(response, secrets, body, 0, mk.endpoint_id if mk else None)
    if free_poll:
        _set_response_header(response, "X-Treg-Cost-Micro", "0")
        if smoothed:
            _set_response_header(response, "X-Treg-Smoothed", " ".join(smoothed))
    _answered(body if served_hit or (free_poll and not streaming_free_result) else task_answer)
    return response


def _response_retention_forbidden(endpoint_id: str | None) -> bool:
    entry = catalog_store.load().by_id.get(endpoint_id or "")
    return bool(entry and entry.get("response_retention") == "forbidden")


def _dispatched(context: CallContext):
    def mark() -> None:
        context.dispatched = True
    return mark


def _reached_provider(context: CallContext):
    def mark() -> None:
        context.reached_provider = True
    return mark


def _routed_event(request: _ApplicationRequest, ep: dict, status: int, *,
                  refused_by: str | None = None, charged: int | None, duration_ms: int | None,
                  response: UpstreamResponse | None = None, failure: CallFailure | None = None) -> None:
    """The routed parent's one call event. The router left what it decided on the context
    (`route_summary`); a refusal before planning leaves none, and the event says only that."""
    summary = request.context.route_summary or {}
    if failure is not None and failure.kind in SUPPRESSION_REFUSALS:
        summary = {}
    # What the builder keeps alive: the caller's body (the identity) and the assembled answer
    # (the output), measured by sizes already known, never by walking the objects here.
    try:
        answer_size = int(routed._header(response, "content-length") or 0) if response else 0
    except ValueError:
        answer_size = 0
    call_event_app.emit(
        "call", org_id=request.caller.org_id, endpoint_id=ep["id"], capability=ep.get("capability"),
        call_ref=request.context.call_ref,
        identity=({**summary["identity"], "cursor": summary["cursor"]}
                  if summary.get("cursor") is not None and isinstance(summary.get("identity"), dict)
                  else summary.get("identity")),
        output=None if _response_retention_forbidden(summary.get("served_by")) else summary.get("output"),
        answers_allowed=request.caller.org.archive_opt_out_at is None
        and not _response_retention_forbidden(summary.get("served_by")),
        client=_client_name(request), provider="treg", credential_tier="routed",
        status_code=status, refused_by=refused_by, hit=summary.get("hit"),
        verdict=summary.get("verdict"), cost_charged_micro=charged, duration_ms=duration_ms,
        served_by=summary.get("served_by"), tried_count=summary.get("tried_count"),
        check_verdict=summary.get("check_verdict"), route_rule=summary.get("route_rule"),
        retained_extra=int(summary.get("size") or 0) + answer_size,
        input_meta={**(_funding_meta(request, None, failure=failure) or {}), **_cost_skip_meta(summary)})
    call_errors.emit(status, org_id=request.caller.org_id, call_ref=request.context.call_ref,
                     road="routed", endpoint_id=ep["id"], provider="treg", tier="routed",
                     refused_by=refused_by, failure=failure, answered=failure is None)


def _cost_skip_meta(summary: dict) -> dict[str, str]:
    """The candidates a routed call left unasked because of its cost ceiling, and that ceiling."""
    if not summary.get("cost_skipped"):
        return {}
    return {"route_cost_skipped": ",".join(summary["cost_skipped"]),
            "route_max_cost_micro": str(summary["max_cost_micro"])}


def _finished_on_submission(mk, body: bytes) -> bool:
    try:
        document = json.loads(body)
    except (ValueError, UnicodeDecodeError):
        return False
    return asynctasks_rules.finished_on_submission(mk.async_descriptor, document)


def _pending_submission(mk, body: bytes) -> tuple[bool, bool]:
    """(accepted, pending) for a 2xx async submission body: whether it names a valid job and
    whether that job still awaits a terminal result (false when finished on submission or failed)."""
    if _submission_rejected(mk, body):
        return False, False
    try:
        document = json.loads(body)
    except (ValueError, UnicodeDecodeError):
        return False, False
    if (asynctasks_rules.finished_on_submission(mk.async_descriptor, document)
            or asynctasks_rules.classify_terminal(mk.async_descriptor, document) in ("failure", "billed_failure")):
        return True, False
    return True, True


def _submits(mk) -> bool:
    """A row whose answer may be a job or task id rather than an answer: it creates something the
    caller owns (`resource_ownership.produces`: a job, a snapshot, a crawl) or it is async."""
    produces = (mk.resource_ownership or {}).get("produces") or []
    return bool(mk.async_descriptor or any(not item.get("optional") for item in produces))


def _hands_over_job(mk, body: bytes) -> bool:
    """Whether this answer of a row that only sometimes starts a job (`optional`) names one."""
    produces = (mk.resource_ownership or {}).get("produces") or []
    if not any(item.get("optional") for item in produces):
        return False
    try:
        return bool(async_task_app.jobs_named(mk, json.loads(body)))
    except ValueError:
        return False


def _job_hold(context, mk):
    """The routed call's hold on the task this owned poll reads, when its routed call closes it."""
    if not mk.async_owner_call_id or context.deferred_settles is None:
        return None
    return next((item for item in context.deferred_settles
                 if isinstance(item, async_task_app.JobHold) and item.call_id == mk.async_owner_call_id),
                None)


async def _job_result_withheld(mk, org_id: int, exc: CallFailure) -> CallFailure:
    """A job's result withheld in enforce mode (read by a poll, a result read or a download on
    treg's key), told what became of the job. A job still pending is released, once, for good (a
    listed person, an unreadable result); a check that could not run leaves it pending. A job
    already charged stays charged: nothing here can refund it."""
    if exc.kind not in suppression_answer.REFUSALS or (
            not mk.async_owner_call_id and mk.cost_type != "free"):
        return exc  # a paid read (a page by cursor, a priced result) is withheld as itself
    job = mk.async_owner_call_id or mk.job_call_id
    road = "poll" if mk.async_owner_call_id else "fetch"
    if job is None:
        if async_task_app.reads_job(mk) is None:
            return exc
        suppression_answer.count_job(mk.endpoint_id, road, paid_before=True)
        return suppression_answer.for_job(exc, charged=suppression_answer.JOB_CHARGED)
    status = None
    try:
        status = await async_task_app.withhold_owned_poll(
            job, release=exc.kind != "suppression_answer_timeout")
    except Exception:
        logging.getLogger("treg.asynctasks").warning(
            "could not release the withheld task %s; the worker will", job, exc_info=True)
    if status == "withheld":
        suppression_answer.count_job(mk.endpoint_id, road, paid_before=False)
        if not mk.metered:
            await suppression_paid.note(org_id, mk.endpoint_id, mk.params_hash, remember=False)
    if status is None:
        # No task row: the job was settled when it was submitted.
        charged = suppression_answer.JOB_PAID if mk.job_call_id and not mk.async_owner_call_id else None
    else:
        charged = suppression_answer.JOB_SETTLED if status == asynctasks_rules.SETTLED else None
    if charged is not None:
        suppression_answer.count_job(mk.endpoint_id, road, paid_before=True)
    return suppression_answer.for_job(exc, charged=charged, job_call_id=job)


def _names_task(mk, call_ref: str) -> bool:
    """An answer `/tasks/` may follow: an async row's, on a root call. A routed child's task is
    named under its parent's id, by the parent (route.py)."""
    return mk is not None and bool(mk.async_descriptor) and ":" not in call_ref


async def _remember_task(mk, org_id: int, tags: dict | None, call_ref: str, answer: bytes,
                         *, accepted: bool | None = None) -> None:
    try:
        await async_task_app.remember_relayed_task(
            call_ref, org_id, mk.endpoint_id, mk.async_descriptor, answer, tags,
            accepted=not _submission_rejected(mk, answer) if accepted is None else accepted)
    except Exception:
        logging.getLogger("treg.asynctasks").warning(
            "could not record the task of call %s on %s", call_ref, mk.endpoint_id, exc_info=True)


async def _remember_end_user_jobs(mk, org_id: int, end_user_id: int,
                                  response: UpstreamResponse) -> UpstreamResponse:
    response, whole = await _read_whole_if_small(response, _ERROR_SCAN_MAX)
    identity = whole and _decompress_for_scan(whole, _response_header(response, "content-encoding") or "")
    if identity:
        try:
            await async_task_app.remember_end_user_jobs(mk, org_id, end_user_id, identity)
        except Exception:
            logging.getLogger("treg.asynctasks").warning(
                "could not record an end user's job on %s", mk.endpoint_id, exc_info=True)
    return response


def _unfinished_submission(mk, body: bytes) -> bool:
    """A submitting row's answer that is not a finished answer: the archive keeps nothing a later
    identical question could replay, or it would be sold another team's job or task id instead of
    one of its own. A `terminal_on_submission` row's finished answer is an answer, so it may stay."""
    return (_submits(mk) and not _finished_on_submission(mk, body)) or _hands_over_job(mk, body)


def _only_submits(mk) -> bool:
    """A submitting row never served from the archive: every call must reach the provider. A row
    that may answer at once (`terminal_on_submission`) archives only finished answers, so it may."""
    return _submits(mk) and (mk.async_descriptor or {}).get("terminal_on_submission") is not True


def submission_state(mk, status: int, body: bytes) -> tuple[bool, str]:
    """(deferred, rejected) for one answer: whether a `when: terminal` 2xx is an accepted task
    left pending for its terminal outcome, and why one is not an accepted submission ("" when it
    is). Every other answer settles now. Pure: reads only this checkout's catalog."""
    if not (mk.settlement_basis.get("when") == "terminal" and 200 <= status < 300):
        return False, ""
    rejected = _submission_rejected(mk, body)
    # A provider that may answer at once (`terminal_on_submission`) and did: an ordinary settle,
    # on the same hold, with no pending task.
    return not rejected and not _finished_on_submission(mk, body), rejected


def _submission_rejected(mk, body: bytes) -> str:
    """Why a 2xx answer from an async endpoint is NOT an accepted submission ("" when it is): the
    body is not JSON, it fails the endpoint's `expect` envelope rule, or the descriptor finds no
    task id (or an off-allow-list poll URL) in it. Decided on the request path so the hold closes
    at zero now instead of being parked until the 24-hour deadline."""
    try:
        document = json.loads(body)
    except (ValueError, UnicodeDecodeError):
        return "submission_not_json"
    if asynctasks_rules.answered_on_submission(mk.async_descriptor, document) is not None:
        # No job started and the answer says so: a finished answer, not a rejected submission.
        return ""
    endpoint = catalog_store.load().by_id.get(mk.endpoint_id) or {}
    if catalog_outcome.expect_failure(endpoint, document) is not None:
        return "submission_expect_failed"
    try:
        asynctasks_rules.extract_submission(mk.async_descriptor or {}, document)
    except asynctasks_rules.ExtractionError:
        return "submission_without_task_id"
    return ""
