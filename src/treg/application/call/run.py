"""One root call through the whole call road, whichever entry it came through: the team's flow
control, `execute_call`, and the same record on every exit. An entry turns the result into its own
answer: HTTP into a response, MCP into a tool result."""
from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import TypeVar
from urllib.parse import urlsplit

import httpx

from ... import analytics, audit, call_variant, hints
from ...client_identity import mcp_host_of
from ...config import get_settings
from ...domain.catalog import store as catalog_store
from ...ids import new_id, new_sponsored_call_id
from ...infra import org_concurrency, org_flow_control, org_traffic
from ...infra.db import answers_db_busy
from . import call_errors, controls
from . import reserve as call_reserve
from . import sponsored as sponsored_call
from .controls import Control, Entry
from .idempotency import _release_idempotent_claim
from . import notice as user_notice
from .invite import campaign_words, catalog_endpoint, invitation, review_endpoint
from .service import _refusal_kind, _tool_called_props, create_call_context, execute_call
from .types import (
    SUPPRESSION_REFUSALS,
    CallContext,
    CallFailure,
    CallInput,
    ClientInfo,
    ResolutionFailed,
    UpstreamResponse,
)

_log = logging.getLogger("treg")
T = TypeVar("T")
E = TypeVar("E", bound="CallEnded")

FlowRejected = (org_concurrency.AdmissionRejected, org_flow_control.PauseRejected)
_ROUTED_FALLBACK_FAILURE_KINDS = frozenset({
    "share_busy", "provider_rate_limited", "provider_capacity", "upstream_busy",
    "connect_failed", "read_timeout", "platform_account_retired", "platform_account_split",
    "platform_account_unavailable",
})


class CallEnded(Exception):
    """The call ended without an answer, and its exit is recorded. `__cause__` is what ended it,
    and `context` how far the call got, if it got a context at all."""

    def __init__(self, call_ref: str, cost_micro: int | None, failure_kind: str | None = None) -> None:
        super().__init__(call_ref)
        self.call_ref = call_ref
        self.cost_micro = cost_micro
        self.failure_kind = failure_kind
        self.context: CallContext | None = None


class CallRefused(CallEnded):
    """treg answers instead of the provider: `failure` has the `status_code` and `detail`, a
    `retry_after_s`, and a `kind` when it is a `CallFailure`."""

    def __init__(self, call_ref: str, cost_micro: int | None, failure: Exception, *,
                 routed_tool: str | None = None, failure_kind: str | None = None) -> None:
        super().__init__(call_ref, cost_micro, failure_kind)
        self.failure = failure
        self.routed_tool = routed_tool

    def alternative_context(self) -> CallContext | None:
        """The resolved catalog call for a capacity refusal that permits other providers.

        A preflight refusal can occur after checking a pin but before building the MarketplaceCall.
        """
        ctx, failure = self.context, self.failure
        if (not isinstance(failure, CallFailure)
                or failure.kind not in ("provider_capacity", "provider_rate_limited", "sponsored_unavailable")
                or ctx is None or ctx.input.catalog_only or ctx.target is not None or not ctx.endpoint_id
                or (ctx.marketplace and ctx.marketplace.capability_pinned)
                or (isinstance(failure, ResolutionFailed) and failure.capability_pinned)):
            return None
        return ctx


class CallSaturated(CallEnded):
    """treg's database refused it a connection."""


class CallCrashed(CallEnded):
    """An exception treg did not expect."""


@dataclass
class CallResult:
    context: CallContext
    # Whoever takes the result closes it, which also gives back the team's slot.
    answer: UpstreamResponse
    # The routed endpoint for the same capability, when the answer suggests trying it.
    routed_tool: str | None


@dataclass(frozen=True)
class Hint:
    kind: str
    text: str | None
    for_user: bool = False


async def run_call(call: CallInput, upstream_client: httpx.AsyncClient, *, exit_path: str,
                   traffic: org_traffic.Observation | None,
                   finish: Callable[[CallResult], Awaitable[T]]) -> T:
    """Run `call` and return `finish(result)`. `finish` takes the answer: it closes it or hands it
    to what will. A failure in `finish` is recorded like any other exit, and a call that ends
    without an answer raises `CallEnded`. `exit_path` is the path an exit's audit row names."""
    caller = call.caller
    org_traffic.identify_on(traffic, caller.org_id, enter=True, api_key_id=caller.api_key_id)
    exit = _Exit(call, exit_path)
    try:
        context = create_call_context(call)
    except CallFailure as exc:
        raise await exit.refused(exc) from exc
    exit.context = context
    sponsored = call.sponsored is not None
    deadline = asyncio.timeout(sponsored_call.deadline_s()) if sponsored else None
    slot = answer = None
    handed = False
    try:
        slot = await admit_team_flow(controls.entry_of(call), caller.org_id, context.call_ref)
        if deadline is None:
            answer = await execute_call(context, upstream_client)
        else:
            async with deadline:
                answer = await execute_call(context, upstream_client)
        answer.close = org_concurrency.cleanup_once(
            answer.close if slot is None else _releasing(slot, answer.close))
        result = CallResult(context, answer, routed_alternative(
            context, answer.status, result_state=_header(answer, "x-treg-result-state")))
        handed = True
        try:
            return await finish(result)
        except BaseException:
            await answer.close()
            raise
    except FlowRejected as exc:
        raise await exit.refused(exc) from exc
    except CallFailure as exc:
        routed = None
        if exc.kind == "provider_paused" and not sponsored:
            routed = exc.detail.get("replacement") if isinstance(exc.detail, dict) else None
        elif exc.kind in _ROUTED_FALLBACK_FAILURE_KINDS and not sponsored:
            routed = routed_alternative(context, exc.status_code, availability_failure=True)
        raise await exit.refused(exc, routed_tool=routed) from exc
    except Exception as exc:
        if answers_db_busy(exc):
            raise await exit.ended(CallSaturated, 503, "db_pool") from exc
        if deadline is not None and isinstance(exc, TimeoutError) and deadline.expired():
            raise await exit.refused(sponsored_call.past_deadline(context.endpoint_id)) from exc
        if not sponsored:
            raise await exit.ended(CallCrashed, 500, "unexpected_exception") from exc
        # A sponsored call answers even this in treg's error shape, not as a bare 500.
        _log.exception("event=sponsored_call_failed call_ref=%s", context.call_ref)
        await exit.ended(CallCrashed, 500, "unexpected_exception")
        raise await exit.refused(sponsored_call.internal_error(context.endpoint_id),
                                 failure_kind="unexpected_exception") from exc
    finally:
        org_traffic.describe_on(traffic, tool_name=context.tool_name, endpoint_id=context.endpoint_id,
                                replay_of=None if sponsored else context.replay_of,
                                provider=context.provider, credential_tier=context.credential_tier,
                                refused_by=context.refused_by)
        if not handed:
            if answer is not None:
                await answer.close()
            elif slot is not None:
                await slot.finish(None)


def _releasing(slot: org_concurrency.Slot, close: Callable[[], Awaitable[None]]):
    async def release() -> None:
        await slot.finish(close)
    return release


def _header(answer: UpstreamResponse, name: str) -> str | None:
    wanted = name.encode("latin-1")
    return next((value.decode("latin-1") for key, value in answer.raw_headers if key.lower() == wanted), None)


async def admit_team_flow(entry: Entry, org_id: int, call_ref: str) -> org_concurrency.Slot | None:
    """The team's flow control for a root call through `entry`, as `controls.TABLE` has it: the
    operator's pause, then one admission for its concurrency and rate limits. Returns the slot the
    caller releases, if one was taken."""
    pause, concurrency, rate = (controls.enforces(control, entry) for control in (
        Control.ORG_PAUSE, Control.ORG_CONCURRENCY, Control.ORG_RATE))
    if not (pause or concurrency or rate):
        return None
    snapshot = await org_flow_control.check(org_id, call_ref, pause=pause)
    if snapshot is None:
        return None
    return await org_concurrency.acquire(
        org_id, limit=snapshot.max_in_flight if concurrency else None, version=snapshot.version,
        rate_limit=snapshot.rate_limit if rate else None)


class _Exit:
    """What every exit without an answer leaves: an audit row (none for a sponsored call), a call
    error, and the idempotency label given back. A call the road already audited keeps its row."""

    def __init__(self, call: CallInput, path: str) -> None:
        self.call = call
        self.path = path
        self.context: CallContext | None = None
        self.call_ref = ""

    async def refused(self, failure: Exception, *, routed_tool: str | None = None,
                      failure_kind: str | None = None) -> CallRefused:
        await self._record(failure.status_code, failure=failure)
        return self._ended(CallRefused(self.call_ref, self._cost(), failure, routed_tool=routed_tool,
                                       failure_kind=failure_kind))

    async def ended(self, kind: type[CallEnded], status_code: int, failure_kind: str) -> CallEnded:
        await self._record(status_code, failure_kind=failure_kind)
        return self._ended(kind(self.call_ref, self._cost(), failure_kind))

    def _ended(self, ended: E) -> E:
        ended.context = self.context
        return ended

    def _cost(self) -> int | None:
        return self.context.cost_micro if self.context is not None else None

    async def _record(self, status_code: int, *, failure: Exception | None = None,
                      failure_kind: str | None = None) -> None:
        call, context = self.call, self.context
        if not self.call_ref:
            self.call_ref = (context.call_ref if context is not None
                             else new_sponsored_call_id() if call.sponsored is not None else new_id())
        if context is None or not context.audited:
            self._write(status_code, failure, failure_kind)
        if context is not None:
            context.audited = True
            claim, context.idempotency = context.idempotency, None
            await _release_idempotent_claim(claim)

    def _write(self, status_code: int, failure: Exception | None, failure_kind: str | None) -> None:
        call, context, call_ref = self.call, self.context, self.call_ref
        caller = call.caller
        rest = call.raw_rest
        kind = getattr(failure, "kind", None)
        refused_by = "capacity" if kind in call_reserve.LIMIT_CHECK_UNAVAILABLE else _refusal_kind(status_code)
        if call.sponsored is None:
            audit.record_call(
                org_id=caller.org_id, user_email=caller.email, tool_name=rest.split("/", 1)[0] or "—",
                method=call.method,
                path="/call/" + rest.split("/", 1)[0] if kind in SUPPRESSION_REFUSALS else self.path,
                status_code=status_code, client=call.client.name, refused_by=refused_by,
                api_key_id=caller.api_key_id, api_key_name=caller.api_key_name,
                api_key_prefix=caller.api_key_prefix,
                telemetry={"call_ref": call_ref, "tags": dict(caller.membership.pinned_tags or {}) or None,
                           "end_user_id": getattr(getattr(context, "meta", None), "end_user_id", None)})
        else:
            ep = catalog_store.load().by_id.get(rest) or {}
            marketplace = getattr(context, "marketplace", None)
            endpoint_id = getattr(context, "endpoint_id", None) or getattr(marketplace, "endpoint_id", None) or ep.get("id")
            provider = getattr(context, "provider", None) or getattr(marketplace, "provider", None) or ep.get("provider")
            call_errors.emit(status_code, org_id=caller.org_id, call_ref=call_ref, road="catalog",
                             endpoint_id=endpoint_id, provider=provider, refused_by=refused_by,
                             failure=failure, kind=failure_kind, answered=False)
            props = _tool_called_props(call.method, call.client, tool_name=endpoint_id or "-",
                                       status_code=status_code, call_ref=call_ref, team=caller.org.slug,
                                       own_tool=False,
                                       refused_by=refused_by, answered=False)
            props |= {"funding": "sponsored", "endpoint_id": endpoint_id, "provider": provider,
                      "failure_kind": getattr(failure, "log_kind", None) or kind or failure_kind}
            if reason := getattr(failure, "sponsor_reason", None):
                props["sponsor_refusal_reason"] = reason
            analytics.capture(caller.email, "tool_called", props, groups={"team": caller.org.slug})
            return
        marketplace = getattr(context, "marketplace", None)
        target = getattr(context, "target", None)
        call_errors.emit(
            status_code, org_id=caller.org_id, call_ref=call_ref,
            road="catalog" if marketplace is not None else "own_tool" if target is not None else "unresolved",
            endpoint_id=getattr(marketplace, "endpoint_id", None),
            provider=getattr(marketplace, "provider", None),
            tier=getattr(marketplace, "tier", None), refused_by=refused_by,
            failure=failure, kind=failure_kind,
            billed_oauth=bool(getattr(marketplace, "billed_oauth", False)), answered=False)
        if failure_kind:
            capture_exceptional_call(call.method, call.client, rest, context, email=caller.email,
                                     team_slug=caller.org.slug, call_ref=call_ref,
                                     status_code=status_code, failure_kind=failure_kind)


def capture_exceptional_call(method: str, client: ClientInfo, rest: str, context: CallContext | None, *,
                             email: str, team_slug: str, call_ref: str, status_code: int,
                             failure_kind: str) -> None:
    """Mirror a call that never reached the normal audit funnel without leaking request data."""
    marketplace = getattr(context, "marketplace", None)
    target = getattr(context, "target", None)
    tool_name = (
        getattr(marketplace, "endpoint_id", None)
        or getattr(getattr(target, "tool", None), "name", None)
        or rest.split("/", 1)[0]
        or "-"
    )
    props = _tool_called_props(
        method, client, tool_name=tool_name, status_code=status_code, call_ref=call_ref, team=team_slug,
        own_tool=False if marketplace is not None else True if target is not None else None,
        refused_by=None, answered=False,
    ) | {"failure_kind": failure_kind, "provider": None, "endpoint_id": None}
    if marketplace is not None:
        props |= {"provider": marketplace.provider, "endpoint_id": marketplace.endpoint_id,
                  "tier": marketplace.tier, "metered": marketplace.metered, "cost_type": marketplace.cost_type}
    elif target is not None:
        props["provider"] = urlsplit(target.upstream).hostname or ""
    analytics.capture(email or "anonymous", "tool_called", props,
                      groups={"team": team_slug} if team_slug else None)


def async_descriptor(context: CallContext) -> bytes | None:
    """The catalog's async descriptor for the endpoint the call answered, encoded for a header. An
    idempotent replay returns before marketplace resolution, so the endpoint is then read from the
    path itself: a `--await` retry of a stored submission must still learn how to poll the task
    that is already running."""
    marketplace = context.marketplace
    endpoint_id = (marketplace.endpoint_id if marketplace is not None
                   else context.input.raw_rest.split("?", 1)[0])
    endpoint = catalog_store.load().by_id.get(endpoint_id)
    descriptor = endpoint.get("async") if endpoint else None
    if not descriptor:
        return None
    return json.dumps(descriptor, ensure_ascii=True, separators=(",", ":")).encode("ascii")


_RESERVED = frozenset({b"x-treg-hint", b"x-treg-hint-text", b"x-treg-hint-audience", b"x-treg-review", b"x-treg-routed-tool",
                       b"x-treg-user-notice",
                       call_variant.SPONSORED_OUTCOME.encode()})


async def answer_headers(result: CallResult, *, guidance: bool = True) -> tuple[tuple[bytes, bytes], ...]:
    """The answer's headers as an entry gives them to its caller. Invitations and routed guidance
    are treg's alone, even on a team's own tools, so an upstream's copies never pass; with
    `guidance`, treg's own are added: the async descriptor, the team's waiting notice or else an
    invitation, and the routed tool."""
    headers = [(name, value) for name, value in result.answer.raw_headers if name.lower() not in _RESERVED]
    if not guidance:
        return tuple(headers)
    if (descriptor := async_descriptor(result.context)) is not None:
        headers = [(name, value) for name, value in headers if name.lower() != b"x-treg-async"]
        headers.append((b"x-treg-async", descriptor))
    if (notice := await offer_notice(result)) is not None:
        headers.append((b"x-treg-user-notice", notice.encode("ascii")))
    elif (hint := await offer_hint(result)) is not None:
        headers.append((b"x-treg-hint", hint.kind.encode()))
        if hint.kind == "review":
            headers.append((b"x-treg-review", b"requested"))  # read by CLI <= 0.18
        if hint.text is not None:
            headers.append((b"x-treg-hint-text", hint.text.encode("latin-1", "replace")))
        if hint.for_user:
            headers.append((b"x-treg-hint-audience", b"user"))
    if result.routed_tool:
        headers.append((b"x-treg-routed-tool", result.routed_tool.encode()))
    return tuple(headers)


def record_unstarted(status_code: int, *, method: str, path: str, rest: str, client: ClientInfo,
                     call_ref: str, org_id: int | None = None, email: str = "", team_slug: str = "",
                     key: tuple[int | None, str | None, str | None] = (None, None, None),
                     pins: dict | None = None, failure: Exception | None = None,
                     failure_kind: str | None = None, refused_by: str | None = None,
                     audited: bool = True) -> None:
    """The record of a call refused before it started (`run_call` records every later exit): an
    audit row unless `audited` is false, and a call error. An exit before the caller was known
    records no team, which is still the fact that someone knocked."""
    kind = getattr(failure, "kind", None)
    if refused_by is None and kind in call_reserve.LIMIT_CHECK_UNAVAILABLE:
        refused_by = "capacity"
    refused_by = refused_by or _refusal_kind(status_code)
    if audited:
        key_id, key_name, key_prefix = key
        audit.record_call(
            org_id=org_id, user_email=email, tool_name=rest.split("/", 1)[0] or "—", method=method,
            path="/call/" + rest.split("/", 1)[0] if kind in SUPPRESSION_REFUSALS else path,
            status_code=status_code, client=client.name, refused_by=refused_by, api_key_id=key_id,
            api_key_name=key_name, api_key_prefix=key_prefix,
            telemetry={"call_ref": call_ref, "tags": pins, "end_user_id": None})
    call_errors.emit(status_code, org_id=org_id, call_ref=call_ref, road="unresolved", endpoint_id=None,
                     provider=None, tier=None, refused_by=refused_by, failure=failure, kind=failure_kind,
                     billed_oauth=False, answered=False)
    if failure_kind:
        capture_exceptional_call(method, client, rest, None, email=email,
                                 team_slug=team_slug if org_id is not None else "", call_ref=call_ref,
                                 status_code=status_code, failure_kind=failure_kind)


def routed_alternative(context: CallContext, status: int, *, result_state: str | None = None,
                       availability_failure: bool = False) -> str | None:
    if not catalog_store.routed_discovery_on():
        return None
    endpoint_id = context.endpoint_id
    if not endpoint_id or endpoint_id.startswith("treg."):
        return None
    # A retired or split account can make a provider unavailable with a 409 or 410.
    if not (availability_failure or 200 <= status < 300 or status == 429 or status >= 500
            or result_state == "empty"):
        return None
    catalog = catalog_store.load()
    route = catalog_store.routed_parent(catalog, (catalog.by_id.get(endpoint_id) or {}).get("capability"))
    if route is None or endpoint_id not in (route.get("routed_children") or ()):
        return None
    return route["id"]


async def offer_notice(result: CallResult) -> str | None:
    """The team's waiting notice, on a fresh answer to a client that shows one. A fault here can only
    lose the notice."""
    context, answer = result.context, result.answer
    client = context.input.client
    if ("notice" not in hints.accepted_kinds(client.hints, client.name)
            or context.input.options.end_user is not None
            or not 200 <= answer.status < 300 or context.result_error or context.submission_pending
            or any(_header(answer, name) for name in (
                "x-treg-upstream-failed", "x-treg-idempotent-replay", "x-treg-reserved-micro"))
            or _header(answer, "x-treg-route-outcome") == "pending"
            or _header(answer, "x-treg-result-state") == "empty"):
        return None
    try:
        return await user_notice.take(context)
    except Exception:  # noqa: BLE001 - a fault here can only lose the notice
        return None


async def offer_hint(result: CallResult) -> Hint | None:
    """The invitation this answer carries for its client, if any, decided before the body is read
    (`invite.py`). A fault here can only lose the invitation."""
    context, answer = result.context, result.answer
    client = context.input.client
    try:
        served_via = _header(answer, "x-treg-served-via") or ""
        if (_header(answer, "x-treg-upstream-failed") or context.result_error
                or "overflow:" in served_via):
            return None
        empty = _header(answer, "x-treg-result-state") == "empty"
        pending = (bool(_header(answer, "x-treg-reserved-micro"))
                   or _header(answer, "x-treg-route-outcome") == "pending"
                   or context.submission_pending)
        kind = await invitation(context, answer.status,
                                replayed=bool(_header(answer, "x-treg-idempotent-replay")),
                                accepts=hints.accepted_kinds(client.hints, client.name),
                                empty=empty, pending=pending)
        if kind is None:
            return None
        text = variant = None
        for_user = False
        if kind == "custom":
            variant, text, for_user = campaign_words(context)
        # Words only for a client that declared what it shows: an older one prints its own line,
        # and these name flags (`--rows`) its release may not have.
        elif kind == "mark" or client.hints is not None:
            variant, text = hints.header_text(kind, context.call_ref)
        _capture_hint(context, kind, variant)
        return Hint(kind, text, for_user)
    except Exception:  # noqa: BLE001 - a fault here can only lose the invitation
        return None


def _capture_hint(context: CallContext, kind: str, variant: int | None) -> None:
    """The invitations sent, on every surface: the response-rate denominator, by `sample_weight`.
    Attachment is not display; the client's name says who was asked."""
    weight = (analytics.sample_weight(get_settings().hint_event_sample_percent)
              if kind in ("review", "feedback") else 1.0)
    if weight is None:
        return
    slug = context.input.caller.org.slug
    client = context.input.client
    analytics.capture(analytics.SERVER_DISTINCT_ID, "hint_attached", {
        "kind": kind, "sample_weight": weight, "call_ref": context.call_ref, "client": client.name, **mcp_host_of(client),
        "endpoint_id": catalog_endpoint(context),
        **({"variant": variant} if variant is not None else {}),
        **({"budget": context.review_budget, "credited_endpoint": review_endpoint(context)}
           if kind == "review" else {}),
        **(dict(zip(("campaign", "host", "capability"), context.hint_campaign, strict=True))
           if kind == "custom" else {}),
    }, groups={"team": slug} if slug else None)
