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
open are listed one by one in pools, one pool per payer, either on their own or under the routed
endpoint whose calls alone they serve, and checked against the catalog when treg starts
(`bootstrap`), so a list naming an endpoint that cannot be opened stops treg instead of leaving it
silently closed. Extensions find them by feature detection
(`hasattr(registry, "on_sponsor")`); the API version stays the same.
"""
from __future__ import annotations

import asyncio
import inspect
import logging
import time
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass, replace
from datetime import datetime
from enum import StrEnum
from importlib.metadata import entry_points
from types import MappingProxyType
from typing import TYPE_CHECKING, Literal, Protocol, TypeVar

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
SPONSOR_BALANCE_BUDGET_S = 0.1
SPONSOR_BALANCE_SLOW_S = 0.05
SPONSOR_BALANCE_REST_S = 5.0
_clock = time.monotonic
_T = TypeVar("_T")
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
    """One call is about to run on the deployment's credentials: its key, or its pay-per-use OAuth
    app. `funding` says who pays: the team (`platform`, `billed_oauth`; asked of `call_admission`) or
    not (`sponsored`: the deployment or a sponsor; asked of the sponsor points).

    Asked once the call has resolved and before anything reaches the provider, with no transaction
    open, so no pooled connection waits on the handler. A call on the team's own credential never
    asks. An overflow attempt is covered by the same decision; the context names the provider the
    call asked for, not the aggregator that might serve it.

    The team facts are not equally fresh on both paths. Paid: for a team that has paid,
    `owner_email` and `org_has_paid` may be up to a minute old, and a team that has not paid is read
    on every call, so a top-up counts on the next call. Sponsored: every team fact may be up to a
    minute old, so for up to a minute after a top-up a sponsored call still sees `org_has_paid`
    false. Every other field is this call's own.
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
    # `platform` (the team pays, on the deployment's key), `billed_oauth` (the team pays, through the
    # deployment's pay-per-use OAuth app) or `sponsored` (the deployment or a sponsor pays)
    funding: str
    estimate_micro: int  # the catalog's public price of this one call
    # Where the call was asked from, as treg resolves it (`client_ip.of`, `client_ip.asn_of`); empty
    # when unknown.
    client_ip: str = ""
    client_asn: str = ""
    # Sponsored only: the pool treg chose to pay for this call (`PolicyRegistry.sponsor_pool_for`), and
    # the routed endpoint whose child this is, when the call is one.
    sponsor_pool: str | None = None
    route_id: str | None = None


class CallDecision(StrEnum):
    ALLOW = "allow"
    # Refused before anything is reserved: a 403 that tells the caller to add funds or bring its
    # own key, never which rule decided.
    DENY = "deny"


@dataclass(frozen=True)
class SponsorPool:
    """The sponsored endpoints one payer covers: the deployment's own pool (`label` None), or a
    sponsor's, shown to callers as "sponsored by <label>". `id` is the extension's own and never
    shown. A pool has no daily limit: that can differ per team, so it comes with `PoolBalance`.

    `endpoints` are sponsored however they are called: by their own id, or as a child of a routed
    endpoint. `routes` maps a routed endpoint to the children the pool sponsors only on a call of
    that routed endpoint; called by their own id, they are not. `sources` limits the pool to the
    teams whose source (their first owner's `User.signup_source`) it names; None serves every team.
    `call_max_micro` is the most one sponsored call may hold: treg refuses a dearer one before asking
    `sponsor_admission`, and a routed walk stops there. None leaves it to the extension."""
    id: str
    endpoints: frozenset[str] = frozenset()  # any iterable of endpoint ids; frozen here
    label: str | None = None
    routes: Mapping[str, frozenset[str]] = MappingProxyType({})  # any mapping of iterables; frozen here
    sources: frozenset[str] | None = None  # any iterable of sources; frozen here
    call_max_micro: int | None = None

    def __post_init__(self) -> None:
        if self.call_max_micro is not None and (isinstance(self.call_max_micro, bool)
                                                or not isinstance(self.call_max_micro, int) or self.call_max_micro < 0):
            raise TypeError(f"a pool's call_max_micro must be a whole number of micro-USD, got {self.call_max_micro!r}")
        object.__setattr__(self, "endpoints", _ids(self.endpoints, "a pool's endpoints"))
        if not isinstance(self.routes, Mapping):
            raise TypeError("a pool's routes must map a routed endpoint id to its children")
        object.__setattr__(self, "routes", MappingProxyType(
            {_id(route, "a pool's route"): _ids(children, f"the children of {route}")
             for route, children in self.routes.items()}))
        if self.sources is not None:
            object.__setattr__(self, "sources", _ids(self.sources, "a pool's sources"))

    def serves(self, source: str) -> bool:
        """Whether a team whose source is `source` ('' for none) may use this pool."""
        return self.sources is None or source in self.sources


def _id(value: object, what: str) -> str:
    if not isinstance(value, str):
        raise TypeError(f"{what} must be a string, got {value!r}")
    return value


def _ids(values: object, what: str) -> frozenset[str]:
    if isinstance(values, str):
        raise TypeError(f"{what} must be a collection of strings, not one string")
    return frozenset(_id(v, f"every one of {what}") for v in values)


@dataclass(frozen=True)
class SponsorBalanceContext:
    """A team is looking at the catalog, so there is no endpoint yet. The fields mean what they mean
    in `CallAdmissionContext`; these team facts may be up to a minute old."""
    org_id: int
    user_id: int | None
    caller_email: str
    owner_email: str | None
    org_has_paid: bool
    org_created_at: datetime | None
    api_key_id: int | None


@dataclass(frozen=True)
class PoolBalance:
    """This team's sponsored calls in one pool: `left` today of its daily `limit`,
    0 <= left <= limit, limit > 0. `routes` may hold a narrower balance for calls through one of the
    pool's `routes`, valid the same way. `endpoint_limit`, when set, also caps the team's calls today
    of each of the pool's `endpoints`, and `endpoint_used` says how many it made of those it called.
    `unavailable_until` is the timezone-aware reset of a temporary pause. It does not reduce the
    daily balance."""
    left: int
    limit: int
    routes: Mapping[str, "PoolBalance"] = MappingProxyType({})
    unavailable_until: datetime | None = None
    endpoint_limit: int | None = None
    endpoint_used: Mapping[str, int] = MappingProxyType({})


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
    `retry_after_s` becomes `Retry-After`. `reason` is a machine label for internal telemetry only.
    A 429 may name a public `scope`. Only `team` rules out every other sponsored candidate."""
    status: int
    message: str
    retry_after_s: int | None = None
    reason: str | None = None
    scope: Literal["concurrency", "endpoint", "team"] | None = None


class SponsorOutcome(StrEnum):
    SERVED = "served"  # a paid call with this result would have been charged
    # It would have been charged nothing: the upstream failed or timed out, the call never reached
    # it, or a `per_success` endpoint missed.
    FAILED = "failed"


SPONSOR_NOT_OFFERED = SponsorRefusal(
    400, "Free calls are not offered here. Paid call: the same id without `:free`.")
SPONSOR_UNAVAILABLE = SponsorRefusal(
    503, "Free calls are unavailable right now. Try again in 5 seconds.", retry_after_s=5)


def _valid_refusal(refusal: SponsorRefusal) -> bool:
    retry = refusal.retry_after_s
    return (type(refusal.status) is int and refusal.status in SPONSOR_REFUSAL_STATUSES
            and isinstance(refusal.message, str) and bool(refusal.message.strip())
            and (refusal.reason is None or (isinstance(refusal.reason, str) and bool(refusal.reason.strip())))
            and (retry is None or (type(retry) is int and retry >= 0 and refusal.status != 403)))


SignupCreditHandler = Callable[[SignupCreditContext], Awaitable[CreditDecision]]
CallAdmissionHandler = Callable[[CallAdmissionContext], Awaitable[CallDecision]]
SponsorAdmissionHandler = Callable[[CallAdmissionContext], Awaitable[SponsorGrant | SponsorRefusal]]
SponsorFinishHandler = Callable[..., Awaitable[None]]  # (ctx, grant, outcome) or (..., cost_micro=...)
SponsorBalanceHandler = Callable[[SponsorBalanceContext], Awaitable[Mapping[str, PoolBalance]]]
SponsorTotalHandler = Callable[[SponsorBalanceContext], Awaitable[PoolBalance | None]]
_NO_BALANCE: Mapping[str, PoolBalance] = MappingProxyType({})


@dataclass(frozen=True)
class _Sponsor:
    pools: tuple[SponsorPool, ...]
    pool_of: Mapping[str, tuple[SponsorPool, ...]]  # endpoint id -> the pools that open it, `_first` order
    route_of: Mapping[str, tuple[SponsorPool, ...]]  # routed endpoint id -> the pools that open it
    admission: SponsorAdmissionHandler
    finish: SponsorFinishHandler
    balance: SponsorBalanceHandler
    finish_takes_cost: bool = False
    total: SponsorTotalHandler | None = None


def _takes_cost(handler: SponsorFinishHandler) -> bool:
    try:
        inspect.signature(handler).bind(None, None, None, cost_micro=0)
    except (TypeError, ValueError):
        return False
    return True


def _first(pools: list[SponsorPool]) -> tuple[SponsorPool, ...]:
    """A pool for some sources before the pool for every team, so a team's own source pool pays."""
    return tuple(sorted(pools, key=lambda pool: pool.sources is None))


def _pool_of(pools: tuple[SponsorPool, ...]) -> Mapping[str, tuple[SponsorPool, ...]]:
    found: dict[str, list[SponsorPool]] = {}
    for pool in pools:
        for e in pool.endpoints:
            found.setdefault(e, []).append(pool)
    return MappingProxyType({e: _first(owners) for e, owners in found.items()})


def _route_of(pools: tuple[SponsorPool, ...]) -> Mapping[str, tuple[SponsorPool, ...]]:
    found: dict[str, list[SponsorPool]] = {}
    for pool in pools:
        for route in pool.routes:
            found.setdefault(route, []).append(pool)
    return MappingProxyType({route: _first(owners) for route, owners in found.items()})


def _serving(owners: tuple[SponsorPool, ...], source: str) -> SponsorPool | None:
    return next((pool for pool in owners if pool.serves(source)), None)


def _overlap(a: SponsorPool, b: SponsorPool) -> bool:
    """Whether neither pool comes first for some team: both serve every team, or both name one
    source. A pool for some sources beside the one for every team is fine (`_first`)."""
    if (a.sources is None) != (b.sources is None):
        return False
    return a.sources is None or bool(a.sources & b.sources)


def _pool_problems(pools: tuple[SponsorPool, ...]) -> list[str]:
    problems: list[str] = []
    ids: set[str] = set()
    owner: dict[str, list[SponsorPool]] = {}
    route_owner: dict[str, list[SponsorPool]] = {}
    for pool in pools:
        if not isinstance(pool.id, str) or not pool.id.strip():
            problems.append(f"pool id {pool.id!r} is empty or not a string")
        elif pool.id in ids:
            problems.append(f"pool id {pool.id!r} is used twice")
        else:
            ids.add(pool.id)
        if pool.label is not None and (not isinstance(pool.label, str) or not pool.label.strip()):
            problems.append(f"pool {pool.id!r} has a label that is neither None nor a non-empty string")
        for endpoint_id in sorted(pool.endpoints):
            problems += [f"{endpoint_id} is in pools {other.id!r} and {pool.id!r}"
                         for other in owner.get(endpoint_id, ()) if _overlap(other, pool)]
            owner.setdefault(endpoint_id, []).append(pool)
        for route, children in sorted(pool.routes.items()):
            problems += [f"route {route} is in pools {other.id!r} and {pool.id!r}"
                         for other in route_owner.get(route, ()) if _overlap(other, pool)]
            route_owner.setdefault(route, []).append(pool)
            if not children:
                problems.append(f"route {route} in pool {pool.id!r} lists no children")
        if pool.sources is not None and (not pool.sources or not all(s.strip() for s in pool.sources)):
            problems.append(f"pool {pool.id!r} has sources that are neither None nor non-empty strings")
    return list(dict.fromkeys(problems))


def _valid_balances(answer: object, pools: Mapping[str, SponsorPool]) -> dict[str, PoolBalance] | None:
    if not isinstance(answer, Mapping):
        return None
    try:
        balances = dict(answer)
    except Exception:  # noqa: BLE001 - a mapping that cannot be read is a bad answer
        return None
    for pool_id, b in balances.items():
        if not (type(pool_id) is str and pool_id in pools and _valid_balance(b)):
            return None
        try:
            routes, used = dict(b.routes), dict(b.endpoint_used)
        except Exception:  # noqa: BLE001 - as above
            return None
        if not all(type(r) is str and r in pools[pool_id].routes and _valid_balance(rb) and not rb.routes
                   and rb.endpoint_limit is None for r, rb in routes.items()):
            return None
        if not all(type(e) is str and type(n) is int and n >= 0 for e, n in used.items()):
            return None
    return balances


def _valid_balance(b: object) -> bool:
    return (isinstance(b, PoolBalance) and type(b.left) is int and type(b.limit) is int
            and 0 <= b.left <= b.limit and b.limit > 0 and isinstance(b.routes, Mapping)
            and isinstance(b.endpoint_used, Mapping)
            and (b.endpoint_limit is None or type(b.endpoint_limit) is int and b.endpoint_limit > 0)
            and (b.unavailable_until is None or isinstance(b.unavailable_until, datetime)
                 and b.unavailable_until.utcoffset() is not None))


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
        self._balance_rests_until = 0.0

    def on_signup_credit(self, handler: SignupCreditHandler) -> None:
        if self._signup_credit is not None:
            raise RuntimeError("a signup_credit handler is already registered")
        self._signup_credit = handler

    def on_call_admission(self, handler: CallAdmissionHandler) -> None:
        if self._call_admission is not None:
            raise RuntimeError("a call_admission handler is already registered")
        self._call_admission = handler

    def on_sponsor(self, *, pools: Iterable[SponsorPool], admission: SponsorAdmissionHandler,
                   finish: SponsorFinishHandler, balance: SponsorBalanceHandler,
                   total: SponsorTotalHandler | None = None) -> None:
        """Offer sponsored calls on the endpoints and routes of `pools`. An endpoint or route is in at
        most one pool for every team, and in source pools whose sources do not overlap; a team's own
        source pool pays before the one for every team. They come together, so nothing is granted
        that cannot be finished. `total`, when given, answers `sponsor_total`. Pools that contradict themselves raise here, naming every problem;
        `bootstrap` then checks their endpoints against the catalog."""
        if self._sponsor is not None:
            raise RuntimeError("sponsor handlers are already registered")
        if isinstance(pools, str):
            raise TypeError("pools must be a collection of SponsorPool, not one string")
        pools = tuple(pools)
        if not all(isinstance(pool, SponsorPool) for pool in pools):
            raise TypeError("every pool must be a SponsorPool")
        if problems := _pool_problems(pools):
            raise ValueError(f"sponsor pools are invalid: {', '.join(problems)}")
        self._sponsor = _Sponsor(pools, _pool_of(pools), _route_of(pools), admission, finish, balance,
                                 _takes_cost(finish), total)

    def close_sponsored_endpoints(self, endpoint_ids: Iterable[str]) -> None:
        """Take `endpoint_ids` out of their pools for the life of the process, so nothing reads them
        as sponsored: `bootstrap` closes the ones this deployment has no platform key to serve. Each
        pool keeps its id and label."""
        if self._sponsor is None:
            return
        closed = frozenset(endpoint_ids)
        pools = tuple(replace(pool, endpoints=pool.endpoints - closed, routes={
            route: children - closed for route, children in pool.routes.items()})
            for pool in self._sponsor.pools)
        self._sponsor = replace(self._sponsor, pools=pools, pool_of=_pool_of(pools), route_of=_route_of(pools))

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
    def sponsor_pools(self) -> tuple[SponsorPool, ...]:
        """As registered, less the endpoints `close_sponsored_endpoints` took out; `bootstrap` checks
        their endpoints against the catalog at startup."""
        return self._sponsor.pools if self._sponsor is not None else ()

    def sponsor_pool_for(self, endpoint_id: str, *, source: str, route: str | None = None) -> SponsorPool | None:
        """The pool that pays for a sponsored call of `endpoint_id` by a team whose source is `source`,
        or None. A child of the routed endpoint `route` is paid by the pool that opens that route for
        this child, when it serves the team; otherwise, as any call, by the one that lists the
        endpoint, when it serves the team."""
        if self._sponsor is None:
            return None
        pool = _serving(self._sponsor.route_of.get(route, ()), source) if route is not None else None
        if pool is not None and endpoint_id in pool.routes[route]:
            return pool
        return _serving(self._sponsor.pool_of.get(endpoint_id, ()), source)

    async def sponsor_balance(self, ctx: SponsorBalanceContext) -> Mapping[str, PoolBalance]:
        """The calls this team has left today per pool id, read-only. Default and failure empty: no numbers.
        Ask it at most once per request, never per catalog row. After a raise, a timeout, or an answer
        that took `SPONSOR_BALANCE_SLOW_S` or more, it rests `SPONSOR_BALANCE_REST_S`, answering empty,
        so a store that hangs costs one request its wait, not every request, even when the extension
        hides its own timeout behind an empty answer."""
        if self._sponsor is None:
            return _NO_BALANCE
        pools = {pool.id: pool for pool in self._sponsor.pools}
        balances = await self._read_balance("sponsor_balance", self._sponsor.balance, ctx,
                                            lambda answer: _valid_balances(answer, pools))
        return _NO_BALANCE if balances is None else MappingProxyType(balances)

    async def sponsor_total(self, ctx: SponsorBalanceContext) -> PoolBalance | None:
        """The calls this team has left today over every pool together, of its daily limit on them all,
        with `unavailable_until` while all of them are paused. None when the extension has no such
        limit or gives no number. It rests with `sponsor_balance`: both read one store."""
        if self._sponsor is None or self._sponsor.total is None:
            return None
        found = await self._read_balance("sponsor_total", self._sponsor.total, ctx,
                                         lambda answer: (answer,) if answer is None or _valid_balance(answer) else None)
        return found[0] if found else None

    async def _read_balance(self, point: str, handler: Callable[[SponsorBalanceContext], Awaitable[object]],
                            ctx: SponsorBalanceContext, valid: Callable[[object], _T | None]) -> _T | None:
        """What `valid` makes of the handler's answer; None while resting and on any failure."""
        if (started := _clock()) < self._balance_rests_until:
            return None
        budget_s = SPONSOR_BALANCE_BUDGET_S
        try:
            async with asyncio.timeout(budget_s):
                answer = await handler(ctx)
        except Exception as exc:  # noqa: BLE001 - any extension failure shows no numbers
            ended = _clock()
            self._balance_rests_until = ended + SPONSOR_BALANCE_REST_S
            return _failed(point, type(exc).__name__, None, "empty",
                           elapsed_ms=(ended - started) * 1000, budget_ms=budget_s * 1000)
        ended = _clock()
        if ended - started >= SPONSOR_BALANCE_SLOW_S:
            self._balance_rests_until = ended + SPONSOR_BALANCE_REST_S
            _failed(point, "Slow", None, "rest", elapsed_ms=(ended - started) * 1000, budget_ms=budget_s * 1000)
        if (found := valid(answer)) is None:
            return _failed(point, "BadOutcome", None, "empty",
                           elapsed_ms=(ended - started) * 1000, budget_ms=budget_s * 1000)
        return found

    async def sponsor_admission(self, ctx: CallAdmissionContext) -> SponsorGrant | SponsorRefusal:
        """Default `SPONSOR_NOT_OFFERED`; failure `SPONSOR_UNAVAILABLE`, never a grant."""
        if self._sponsor is None:
            return SPONSOR_NOT_OFFERED
        budget_s = SPONSOR_ADMISSION_BUDGET_S
        started = _clock()
        try:
            async with asyncio.timeout(budget_s):
                answer = await self._sponsor.admission(ctx)
        except Exception as exc:  # noqa: BLE001 - any extension failure refuses
            return _failed("sponsor_admission", type(exc).__name__, SPONSOR_UNAVAILABLE, "unavailable",
                           elapsed_ms=(_clock() - started) * 1000, budget_ms=budget_s * 1000)
        if isinstance(answer, SponsorGrant):
            global _unfinished
            _unfinished += 1
            return answer
        if isinstance(answer, SponsorRefusal) and _valid_refusal(answer):
            # An unfamiliar scope must not turn a valid refusal into an outage.
            if answer.scope is not None and (answer.status != 429 or type(answer.scope) is not str
                                             or answer.scope not in ("concurrency", "endpoint", "team")):
                return replace(answer, scope=None)
            return answer
        return _failed("sponsor_admission", "BadOutcome", SPONSOR_UNAVAILABLE, "unavailable",
                       elapsed_ms=(_clock() - started) * 1000, budget_ms=budget_s * 1000)

    async def sponsor_finish(self, ctx: CallAdmissionContext, grant: SponsorGrant, outcome: SponsorOutcome,
                             *, cost_micro: int | None = None) -> None:
        """Call once for every grant, on every path. The handler runs to its budget even when the
        caller is cancelled, so counters a grant took are given back. When the handler accepts a
        `cost_micro` keyword argument, it receives the call's raw settled cost in the units of
        `ctx.estimate_micro` (defaulting to `0` on `FAILED` or `ctx.estimate_micro` on `SERVED`)."""
        if self._sponsor is None:
            return
        cost = (0 if outcome is SponsorOutcome.FAILED else max(0, ctx.estimate_micro)) \
            if cost_micro is None else max(0, int(cost_micro))
        extra = {"cost_micro": cost} if self._sponsor.finish_takes_cost else {}
        task = asyncio.create_task(_finish(self._sponsor.finish, ctx, grant, outcome, extra))
        _finishing.add(task)
        task.add_done_callback(_finishing.discard)
        global _unfinished
        _unfinished = max(0, _unfinished - 1)
        await asyncio.shield(task)


# How many grants were handed out whose finish has not started, and the finishes still running:
# what `drain_sponsor_finishes` waits for.
_unfinished = 0
_finishing: set[asyncio.Task] = set()


async def drain_sponsor_finishes() -> None:
    """Shutdown: wait for every grant's finish, so a call the shutdown cancelled still hands its
    grant back. Such a call starts its finish only after its own cleanup, so a grant whose finish
    has not started is waited for up to `SPONSOR_FINISH_BUDGET_S`, and each finish runs to its own
    budget: this returns within about twice the budget."""
    loop = asyncio.get_running_loop()
    give_up = loop.time() + SPONSOR_FINISH_BUDGET_S
    while _finishing or (_unfinished and loop.time() < give_up):
        if _finishing:
            await asyncio.wait(set(_finishing))
        else:
            await asyncio.sleep(0.005)


async def _finish(handler: SponsorFinishHandler, ctx: CallAdmissionContext, grant: SponsorGrant,
                  outcome: SponsorOutcome, extra: dict[str, int]) -> None:
    budget_s = SPONSOR_FINISH_BUDGET_S
    started = _clock()
    try:
        async with asyncio.timeout(budget_s):
            await handler(ctx, grant, outcome, **extra)
    except Exception as exc:  # noqa: BLE001 - nothing left to decide; report it
        _failed("sponsor_finish", type(exc).__name__, None, "dropped",
                elapsed_ms=(_clock() - started) * 1000, budget_ms=budget_s * 1000)


async def _ask(point: str, handler, ctx, budget_s: float, default):
    if handler is None:
        return default
    started = _clock()
    try:
        async with asyncio.timeout(budget_s):
            decision = await handler(ctx)
    except Exception as exc:  # noqa: BLE001 - any extension failure takes the default
        return _failed(point, type(exc).__name__, default,
                       elapsed_ms=(_clock() - started) * 1000, budget_ms=budget_s * 1000)
    if not isinstance(decision, type(default)):
        return _failed(point, "BadOutcome", default,
                       elapsed_ms=(_clock() - started) * 1000, budget_ms=budget_s * 1000)
    return decision


def _failed(point: str, error: str, fallback, outcome: str | None = None, *, elapsed_ms: float, budget_ms: float):
    """Report an extension failure and return the point's default. Only the exception TYPE is
    recorded: an extension's message might name one of its private rules.

    `call_admission` fails at the call rate when an extension breaks, so the log line is written at
    most once per `_FAILED_LOG_EVERY_S` for each point and error, counting the ones it held back.
    The fault event rolls repeats up on its own (`analytics.capture_fault`)."""
    now = _clock()
    last, held = _failed_logged.get((point, error), (None, 0))
    if last is None or now - last >= _FAILED_LOG_EVERY_S:
        _log.warning("event=policy_failed point=%s error=%s outcome=%s suppressed=%d elapsed_ms=%.1f budget_ms=%.1f",
                     point, error, fallback if outcome is None else outcome, held, elapsed_ms, budget_ms)
        _failed_logged[(point, error)] = (now, 0)
    else:
        _failed_logged[(point, error)] = (last, held + 1)
    analytics.capture_fault(component=f"policy.{point}.{error}", fault_type="PolicyFailed", value=f"{point} {error}")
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
