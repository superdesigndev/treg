"""Decision points a deployment's private policy extension can plug into.

treg keeps every defense mechanism public; a hosted deployment may add its own abuse policy on top
through an installed extension, without forking treg. This module is the whole contract between
the two: an extension may import nothing else from treg.

An extension is a package exposing an object under the `treg.extensions` entry-point group, with an
integer `api_version` and an `install(app, registry)` method. `create_app` loads every installed
extension; `TREG_REQUIRED_EXTENSIONS` (comma-separated entry-point names) makes a missing one a
startup failure, so a broken build never serves without the policy its operator relies on.

Each decision point defines its outcomes and what treg does when the extension is slow or fails;
the extension cannot change either. A point with no handler runs its public default, which is
treg's behavior without any extension.

Restricting points (`signup_credit`, `call_admission`) can only take away what treg would give. A
failing extension there is almost always a bug or a misconfiguration on the operator's side, not
something a caller can trigger, so the point falls back to its public default and reports the
failure (a log line and a fault event) for the operator to fix. An extension that wants to be
strict when its own state is missing (a counter store down, say) decides that itself and answers
normally.

The sponsor points (`on_sponsor`) are the one granting category: the deployment pays for a call the
team does not. They fail closed instead: a failing admission refuses the call. The endpoints they
open are listed one by one and checked against the catalog when treg starts (`bootstrap`), so a list
naming an endpoint that cannot be opened stops treg instead of leaving it silently closed. Extensions
find them by feature detection
(`hasattr(registry, "on_sponsor")`); the API version stays the same.
"""
from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from importlib.metadata import entry_points
from typing import TYPE_CHECKING, Protocol

from . import analytics
from .infra import kv

if TYPE_CHECKING:
    from fastapi import FastAPI

POLICY_API_VERSION = 1
ENTRY_POINT_GROUP = "treg.extensions"
SIGNUP_CREDIT_BUDGET_S = 0.3
CALL_ADMISSION_BUDGET_S = 0.02
SPONSOR_ADMISSION_BUDGET_S = 0.25
SPONSOR_FINISH_BUDGET_S = 0.25
SPONSOR_REFUSAL_STATUSES = frozenset({400, 403, 429, 503})
_FAILED_LOG_EVERY_S = 10.0

_log = logging.getLogger("treg")
_failed_logged: dict[tuple[str, str], tuple[float | None, int]] = {}


@dataclass(frozen=True)
class SignupCreditContext:
    """A verified user is about to claim the one-time signup credit for a team they created."""
    user_id: int
    org_id: int
    email: str
    canonical_inbox: str  # the mailbox the credit is limited to (`promotions.promo_inbox`)


class CreditDecision(StrEnum):
    GRANT = "grant"
    # No credit now. Nothing is written: the user stays eligible, and the point is asked again
    # the next time they create a team.
    DEFER = "defer"


@dataclass(frozen=True)
class CallAdmissionContext:
    """treg's own money is about to pay for one call: its key, or its pay-per-use OAuth app.

    Asked once the call has resolved and before anything reaches the provider on treg's account,
    with no transaction open, so no pooled connection waits on the handler. A call paid with the
    team's own credential never asks. An overflow attempt is covered by the same decision; the context
    names the provider the call asked for, not the aggregator that might serve it.

    For a team that has paid, `owner_email` and `org_has_paid` may be up to a minute old. A team
    that has not paid is read on every call, and every other field is this call's own.
    """
    org_id: int
    user_id: int | None
    caller_email: str  # the calling identity: a person, or an agent identity
    owner_email: str | None  # the team's first owner, the person behind every agent identity
    org_has_paid: bool  # the team bought credit at least once and was not refunded for it
    org_created_at: datetime | None
    api_key_id: int | None
    endpoint_id: str
    provider: str
    platform: str  # the catalog row's platform, for example `video-gen`; empty when it has none
    funding: str  # `platform` (treg's key) or `billed_oauth` (treg's pay-per-use OAuth app)
    estimate_micro: int


class CallDecision(StrEnum):
    ALLOW = "allow"
    # Refused before anything is reserved: a 403 that tells the caller to add funds or bring its
    # own key, never which rule decided.
    DENY = "deny"


@dataclass(frozen=True)
class SponsorContext:
    """A caller asked for a sponsored call: the deployment, not the team, would pay for it.

    Asked after the caller is authenticated and before anything reaches the provider. The team facts
    (`owner_email`, `org_has_paid`, `org_created_at`) may be up to a minute old; every other field is
    this call's own. The names shared with `CallAdmissionContext` mean the same thing.
    """
    org_id: int
    user_id: int | None
    caller_email: str  # the calling identity: a person, or an agent identity
    owner_email: str | None  # the team's first owner, the person behind every agent identity
    org_has_paid: bool  # the team bought credit at least once and was not refunded for it
    org_created_at: datetime | None
    api_key_id: int | None
    endpoint_id: str
    provider: str
    platform: str  # the catalog row's platform, for example `video-gen`; empty when it has none
    estimate_micro: int  # the catalog's public price of this one call
    client_ip: str  # empty when unknown
    client_asn: str  # empty when unknown


@dataclass(frozen=True)
class SponsorGrant:
    """The deployment pays for this call. treg never reads `handle`; it hands it back to
    `sponsor_finish` unchanged, in the same process, once the call is over."""
    handle: object = None


@dataclass(frozen=True)
class SponsorRefusal:
    """No sponsored call. `status` is 400 (the endpoint is not sponsored), 403 (this team cannot get
    a sponsored call until something it can change, such as a payment, lifts it; never retried), 429
    (a limit that resets) or 503 (unavailable for now). `message` reaches the caller as written, and
    `retry_after_s` becomes `Retry-After`."""
    status: int
    message: str
    retry_after_s: int | None = None


class SponsorOutcome(StrEnum):
    SERVED = "served"  # a paid call with this result would have been charged
    # It would have been charged nothing: the upstream failed or timed out, the call never reached
    # it, or a `per_success` endpoint missed.
    FAILED = "failed"


SPONSOR_NOT_OFFERED = SponsorRefusal(
    400, "This deployment does not offer sponsored calls. Call the endpoint without :free to pay its normal price.")
SPONSOR_UNAVAILABLE = SponsorRefusal(
    503, "Sponsored calls are unavailable right now. Call the endpoint without :free to pay its normal price.")


def _valid_refusal(refusal: SponsorRefusal) -> bool:
    retry = refusal.retry_after_s
    return (type(refusal.status) is int and refusal.status in SPONSOR_REFUSAL_STATUSES
            and isinstance(refusal.message, str) and bool(refusal.message.strip())
            and (retry is None or (type(retry) is int and retry >= 0 and refusal.status != 403)))


SignupCreditHandler = Callable[[SignupCreditContext], Awaitable[CreditDecision]]
CallAdmissionHandler = Callable[[CallAdmissionContext], Awaitable[CallDecision]]
SponsorAdmissionHandler = Callable[[SponsorContext], Awaitable[SponsorGrant | SponsorRefusal]]
SponsorFinishHandler = Callable[[SponsorContext, SponsorGrant, SponsorOutcome], Awaitable[None]]


@dataclass(frozen=True)
class _Sponsor:
    endpoints: frozenset[str]
    admission: SponsorAdmissionHandler
    finish: SponsorFinishHandler


class PolicyRegistry:
    """Where an extension registers its handlers during `install`. One handler per point.

    Every point takes its default when the handler is slow, raises or answers anything else. The
    budget cancels a handler at its next await; a handler that blocks the event loop is not
    interrupted, so handlers must not block.
    """

    def __init__(self) -> None:
        self._signup_credit: SignupCreditHandler | None = None
        self._call_admission: CallAdmissionHandler | None = None
        self._sponsor: _Sponsor | None = None

    def on_signup_credit(self, handler: SignupCreditHandler) -> None:
        if self._signup_credit is not None:
            raise RuntimeError("a signup_credit handler is already registered")
        self._signup_credit = handler

    def on_call_admission(self, handler: CallAdmissionHandler) -> None:
        if self._call_admission is not None:
            raise RuntimeError("a call_admission handler is already registered")
        self._call_admission = handler

    def on_sponsor(self, *, endpoints: Iterable[str], admission: SponsorAdmissionHandler,
                   finish: SponsorFinishHandler) -> None:
        """Offer sponsored calls on `endpoints`, ids listed one by one and frozen here. The three
        come together, so nothing is granted that cannot be finished."""
        if self._sponsor is not None:
            raise RuntimeError("sponsor handlers are already registered")
        if isinstance(endpoints, str):
            raise TypeError("endpoints must be a collection of endpoint ids, not one string")
        frozen = frozenset(endpoints)
        if not all(isinstance(e, str) for e in frozen):
            raise TypeError("every sponsored endpoint must be an endpoint id string")
        self._sponsor = _Sponsor(frozen, admission, finish)

    @property
    def asks_call_admission(self) -> bool:
        """Whether a handler listens, so treg reads the point's context only when one does."""
        return self._call_admission is not None

    async def signup_credit(self, ctx: SignupCreditContext) -> CreditDecision:
        """Default GRANT."""
        return await _ask("signup_credit", self._signup_credit, ctx, SIGNUP_CREDIT_BUDGET_S,
                          CreditDecision.GRANT)

    async def call_admission(self, ctx: CallAdmissionContext) -> CallDecision:
        """Default ALLOW."""
        return await _ask("call_admission", self._call_admission, ctx, CALL_ADMISSION_BUDGET_S,
                          CallDecision.ALLOW)

    @property
    def offers_sponsored_calls(self) -> bool:
        return self._sponsor is not None

    @property
    def sponsored_endpoints(self) -> frozenset[str]:
        """The ids the extension opened; `bootstrap` checks them against the catalog at startup."""
        return self._sponsor.endpoints if self._sponsor is not None else frozenset()

    def is_sponsored_endpoint(self, endpoint_id: str) -> bool:
        return endpoint_id in self.sponsored_endpoints

    async def sponsor_admission(self, ctx: SponsorContext) -> SponsorGrant | SponsorRefusal:
        """Default `SPONSOR_NOT_OFFERED`; failure `SPONSOR_UNAVAILABLE`, never a grant."""
        if self._sponsor is None:
            return SPONSOR_NOT_OFFERED
        try:
            async with asyncio.timeout(SPONSOR_ADMISSION_BUDGET_S):
                answer = await self._sponsor.admission(ctx)
        except Exception as exc:  # noqa: BLE001 - any extension failure refuses
            return _failed("sponsor_admission", type(exc).__name__, SPONSOR_UNAVAILABLE, "unavailable")
        if isinstance(answer, SponsorGrant) or (isinstance(answer, SponsorRefusal) and _valid_refusal(answer)):
            return answer
        return _failed("sponsor_admission", "BadOutcome", SPONSOR_UNAVAILABLE, "unavailable")

    async def sponsor_finish(self, ctx: SponsorContext, grant: SponsorGrant, outcome: SponsorOutcome) -> None:
        """Call once for every grant, on every path. The handler runs to its budget even when the
        caller is cancelled, so counters a grant took are given back."""
        if self._sponsor is None:
            return
        task = asyncio.create_task(_finish(self._sponsor.finish, ctx, grant, outcome))
        _finishing.add(task)
        task.add_done_callback(_finishing.discard)
        await asyncio.shield(task)


_finishing: set[asyncio.Task] = set()


async def _finish(handler: SponsorFinishHandler, ctx: SponsorContext, grant: SponsorGrant,
                  outcome: SponsorOutcome) -> None:
    try:
        async with asyncio.timeout(SPONSOR_FINISH_BUDGET_S):
            await handler(ctx, grant, outcome)
    except Exception as exc:  # noqa: BLE001 - nothing left to decide; report it
        _failed("sponsor_finish", type(exc).__name__, None, "dropped")


async def _ask(point: str, handler, ctx, budget_s: float, default):
    if handler is None:
        return default
    try:
        async with asyncio.timeout(budget_s):
            decision = await handler(ctx)
    except Exception as exc:  # noqa: BLE001 - any extension failure takes the default
        return _failed(point, type(exc).__name__, default)
    if not isinstance(decision, type(default)):
        return _failed(point, "BadOutcome", default)
    return decision


def _failed(point: str, error: str, fallback, outcome: str | None = None):
    """Report an extension failure and return the point's default. Only the exception TYPE is
    recorded: an extension's message might name one of its private rules.

    `call_admission` fails at the call rate when an extension breaks, so the log line is written at
    most once per `_FAILED_LOG_EVERY_S` for each point and error, counting the ones it held back.
    The fault event rolls repeats up on its own (`analytics.capture_fault`)."""
    now = time.monotonic()
    last, held = _failed_logged.get((point, error), (None, 0))
    if last is None or now - last >= _FAILED_LOG_EVERY_S:
        _log.warning("event=policy_failed point=%s error=%s outcome=%s suppressed=%d",
                     point, error, fallback if outcome is None else outcome, held)
        _failed_logged[(point, error)] = (now, 0)
    else:
        _failed_logged[(point, error)] = (last, held + 1)
    analytics.capture_fault(component="policy", fault_type="PolicyFailed", value=f"{point} {error}")
    return fallback


async def count_use(key: str, window_s: int) -> int | None:
    """Count one use of an extension's `key` in a window that starts at the key's first use and
    lasts `window_s`, shared by every process through the key-value store (per process when none
    is configured). The uses in the window, this one included; None when the store cannot answer,
    for the extension to decide what that means. Keys never meet treg's own."""
    return await kv.store().use(f"policy:{key}", window_s)


class Extension(Protocol):
    api_version: int

    def install(self, app: FastAPI, registry: PolicyRegistry) -> None: ...


# Process-wide: the handlers of the most recent `load_extensions`. A process serves one app, so
# one registry; tests that build several apps restore it themselves.
registry = PolicyRegistry()


def load_extensions(app: FastAPI, required: str = "") -> list[str]:
    """Install every `treg.extensions` entry point into a fresh registry and return their names.

    Refuses to start when an extension targets another API version, fails to install, or a name
    in `required` is not installed.
    """
    global registry
    fresh = PolicyRegistry()
    names: list[str] = []
    for ep in sorted(entry_points(group=ENTRY_POINT_GROUP), key=lambda e: e.name):
        extension: Extension = ep.load()
        version = getattr(extension, "api_version", None)
        if version != POLICY_API_VERSION:
            raise RuntimeError(
                f"extension {ep.name!r} targets policy API {version!r}, treg provides {POLICY_API_VERSION}")
        extension.install(app, fresh)
        names.append(ep.name)
    missing = {name.strip() for name in required.split(",") if name.strip()} - set(names)
    if missing:
        raise RuntimeError(f"required extensions not installed: {', '.join(sorted(missing))}")
    registry = fresh
    if names:
        _log.info("event=policy_extensions_loaded names=%s api=%d", ",".join(names), POLICY_API_VERSION)
    return names
