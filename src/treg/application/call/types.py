"""Framework-neutral call application contracts."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import (
    TYPE_CHECKING, Any, AsyncIterator, Awaitable, Callable, Literal, NamedTuple, Protocol,
)

if TYPE_CHECKING:
    from ...domain.governance.access import DenyRuleView
    from ...models import Media, Tool
    from .settle import _SharedSpool
    from ...policy import CallAdmissionContext, SponsorGrant


Blame = Literal["caller", "treg", "upstream", "org_connection"]

FAILURE_KINDS: dict[str, tuple[Blame, str]] = {
    "metadata_invalid": ("caller", "caller_input"),
    "metadata_pin_mismatch": ("caller", "caller_input"),
    "idempotency_mismatch": ("caller", "caller_input"),
    "idempotency_in_progress": ("treg", "treg_capacity"),
    "idempotency_response_unavailable": ("treg", "treg_error"),
    "invalid_target": ("caller", "caller_input"),
    "tool_access_denied": ("caller", "caller_policy"),
    "target_not_found": ("caller", "not_found"),
    "hub_not_runnable": ("treg", "treg_error"),
    "hub_input_invalid": ("caller", "caller_input"),
    "hub_run_failed": ("upstream", "upstream_error"),
    # A hub run stopped by the caller's price ceiling or a crash in treg (a `hub_run_failed` whose
    # detail names it).
    "hub_run_max_cost": ("caller", "caller_balance_or_cap"),
    "hub_run_crashed": ("treg", "treg_error"),
    "hub_busy": ("caller", "treg_policy"),
    "hub_price_unaffordable": ("caller", "caller_balance_or_cap"),
    "unknown_endpoint": ("caller", "not_found"),
    "target_ambiguous": ("caller", "caller_input"),
    "catalog_retired": ("caller", "treg_policy"),
    "catalog_parameter_invalid": ("caller", "caller_input"),
    "async_resource_not_owned": ("caller", "treg_policy"),
    "poll_not_free": ("treg", "treg_policy"),
    "provider_resource_not_owned": ("caller", "treg_policy"),
    "provider_resource_state_failed": ("treg", "treg_error"),
    "capability_pinned": ("caller", "treg_policy"),
    "policy_denied": ("caller", "caller_policy"),
    "team_on_gateway": ("caller", "caller_policy"),
    # An installed policy extension refused treg's money for this call (`call_admission`).
    "admission_denied": ("caller", "treg_policy"),
    "daily_cap_reached": ("caller", "caller_balance_or_cap"),
    "org_endpoint_quota_exceeded": ("caller", "treg_policy"),
    "trial_allowance_unavailable": ("treg", "treg_capacity"),
    "trial_allowance_reached": ("caller", "caller_balance_or_cap"),
    "platform_cap_unavailable": ("treg", "treg_capacity"),
    "money_admission_timeout": ("treg", "treg_capacity"),
    "money_statement_timeout": ("treg", "treg_capacity"),
    "team_backpressure": ("treg", "treg_capacity"),
    "catalog_price_invalid": ("treg", "treg_error"),
    "platform_daily_cap_reached": ("caller", "caller_balance_or_cap"),
    "tag_budget_unavailable": ("treg", "treg_capacity"),
    "tag_cardinality_exceeded": ("caller", "caller_input"),
    "tag_blocked": ("caller", "caller_policy"),
    "tag_call_cap_reached": ("caller", "caller_balance_or_cap"),
    "tag_spend_cap_reached": ("caller", "caller_balance_or_cap"),
    "end_user_call_cap_reached": ("caller", "caller_balance_or_cap"),
    "end_user_spend_cap_reached": ("caller", "caller_balance_or_cap"),
    "member_spend_cap_unavailable": ("treg", "treg_capacity"),
    "member_spend_cap_reached": ("caller", "caller_balance_or_cap"),
    "insufficient_balance": ("caller", "caller_balance_or_cap"),
    "free_credit_excludes_video": ("caller", "caller_balance_or_cap"),
    # treg's OWN vendor account for the provider is out (balance/quota) — a 503 the caller cannot
    # fix, answered before any hold exists, with the same-capability alternatives named.
    "provider_capacity": ("treg", "treg_capacity"),
    # This deployment paused the provider (TREG_PAUSED_PROVIDERS): refused before any hold.
    "provider_paused": ("treg", "treg_policy"),
    # Fair share: the provider on treg's key is fully used and this team already holds calls on it
    # (domain/capacity/fair_share.py). Not charged; a routed job moves to its next provider.
    "share_busy": ("caller", "treg_policy"),
    # treg's account for the provider is at its declared rate (domain/capacity/rate_observe.py):
    # refused before it was sent, not charged; a routed job moves to its next provider.
    "provider_rate_limited": ("treg", "treg_capacity"),
    # Routed endpoints (treg.<capability>): the caller's identity fits no provider, or the
    # ceiling they set is below the cheapest candidate, or every candidate failed.
    "route_no_candidate": ("caller", "caller_input"),
    "route_max_cost": ("caller", "caller_balance_or_cap"),
    "route_failed": ("upstream", "upstream_error"),
    "route_caller_fault": ("caller", "caller_input"),
    "route_not_found": ("caller", "not_found"),       # the requested page or record does not exist at its source
    "injection_failed": ("treg", "treg_error"),
    "platform_account_retired": ("treg", "our_provider_account"),
    "platform_account_split": ("treg", "our_provider_account"),
    "platform_account_unavailable": ("treg", "our_provider_account"),
    "ssrf_refused": ("treg", "treg_error"),
    # The tool's address with the caller's path and query is no URL httpx can call, or is too long.
    "invalid_url": ("caller", "caller_input"),
    # No connection to the provider was free within the pool wait, or this process already has the
    # provider's cap of calls in flight: nothing was sent, not charged, retry shortly.
    "upstream_busy": ("treg", "treg_capacity"),
    "connect_failed": ("upstream", "upstream_error"),
    "read_timeout": ("upstream", "timeout"),
    "stream_interrupted": ("upstream", "upstream_error"),
    "response_buffer_limit": ("treg", "treg_error"),
    "refresh_failed": ("org_connection", "caller_provider_account"),
    # The team's own key drew out-of-credit answers in a row on this endpoint: treg answered the
    # call itself for a short hold, nothing was sent (infra/own_key_credit.py).
    "own_key_out_of_credit": ("org_connection", "caller_provider_account"),
    "credential_missing": ("org_connection", "caller_provider_account"),
    # The `log_kind` of a `credential_missing` treg's own key should have served: this deployment
    # has no key or allow-list entry for the provider.
    "platform_key_missing": ("treg", "our_provider_account"),
    "authorization_required": ("org_connection", "caller_provider_account"),
    "method_mismatch": ("caller", "caller_input"),
    # A call named one of the team's end users (X-Treg-End-User) who has not connected that provider.
    "end_user_not_connected": ("org_connection", "caller_provider_account"),
    "end_user_invalid": ("caller", "caller_input"),
    "end_users_disabled": ("caller", "treg_policy"),
    "end_user_own_account": ("caller", "treg_policy"),
    "end_user_provider_off": ("caller", "treg_policy"),
    "end_user_unsupported": ("caller", "caller_input"),
    "db_pool": ("treg", "treg_capacity"),
    "unexpected_exception": ("treg", "treg_error"),
    # The caller closed its connection before treg had read the request body: nothing was sent
    # upstream and no hold exists yet; the 499 reaches no one.
    "client_disconnected": ("caller", "caller_disconnected"),
    "org_concurrency_limit": ("caller", "treg_policy"),
    "org_rate_limit": ("caller", "treg_policy"),
    "org_traffic_paused": ("caller", "treg_policy"),
    # A sponsored call (`CallInput.sponsored`) this deployment does not pay for: the endpoint is
    # not sponsored, or the request asks for something a sponsored call cannot carry.
    "sponsored_not_offered": ("caller", "caller_input"),
    "sponsored_unsupported": ("caller", "caller_input"),
    # The policy extension's `sponsor_admission` refused it (a limit, a team rule), or could not
    # decide (503).
    "sponsored_refused": ("caller", "treg_policy"),
    # The request would hold more than the pool's `call_max_micro`: treg refuses it before asking.
    "sponsored_over_cap": ("caller", "treg_policy"),
    "sponsored_unavailable": ("treg", "treg_capacity"),
    # It ran past `sponsored.deadline_s` and was stopped (an upstream that kept it open).
    "sponsored_timeout": ("upstream", "timeout"),
    "opted_out": ("caller", "treg_policy"),
    "suppression_unavailable": ("treg", "treg_capacity"),
    "suppression_body_too_large": ("caller", "caller_input"),
    "suppression_body_compressed": ("caller", "caller_input"),
    "opted_out_answer": ("caller", "treg_policy"),
    "suppression_answer_unreadable": ("upstream", "upstream_error"),
    "suppression_answer_error": ("treg", "treg_error"),
    "suppression_answer_timeout": ("treg", "treg_capacity"),
    "suppression_refusal_limit": ("caller", "treg_policy"),
    # treg's sub-account for the team at a provider with team accounts (team-accounts.md): a team
    # with no credit does not get one opened, another call is opening it, or the provider refused.
    "team_account_needs_credit": ("caller", "caller_balance_or_cap"),
    "team_account_opening": ("treg", "treg_capacity"),
    "team_account_unavailable": ("treg", "our_provider_account"),
}

SUPPRESSION_REFUSALS = frozenset({"opted_out", "suppression_unavailable", "suppression_body_too_large",
                                  "suppression_body_compressed", "opted_out_answer",
                                  "suppression_refusal_limit"})


class CallFailure(Exception):
    """A call failure translated once by the HTTP adapter.

    `parameter` and `rule` name the request field a refusal is about and the rule it broke, and
    `log_kind` the failure kind read in place of `kind` where the refusal the caller sees as one
    kind has two causes; all three are for the `call_error` log line only (call_errors.py), and the
    caller sees `detail` alone."""

    def __init__(
        self,
        kind: str,
        *,
        status_code: int,
        detail: str | dict,
        retry_after_s: int | None = None,
        parameter: str | None = None,
        rule: str | None = None,
        log_kind: str | None = None,
        sponsor_reason: str | None = None,
    ) -> None:
        super().__init__(str(detail))
        self.kind = kind
        self.blame = FAILURE_KINDS[kind][0]
        self.status_code = status_code
        self.detail = detail
        self.retry_after_s = retry_after_s
        named = detail.get("parameter") if isinstance(detail, dict) else None
        self.parameter = parameter if parameter is not None else (
            named if isinstance(named, str) else None)
        self.rule = rule
        self.log_kind = log_kind
        self.sponsor_reason = sponsor_reason
        # Response headers the refusal carries besides its own (`X-Treg-Route-Variant` of a
        # routed call that failed after its plan was made).
        self.headers: dict[str, str] = {}


class IntakeFailed(CallFailure):
    """Caller metadata cannot enter the call pipeline."""


class IdempotencyFailed(CallFailure):
    """An idempotency label conflicts with its stored use or active owner."""


class ResolutionFailed(CallFailure):
    """The requested tool or marketplace target cannot be resolved. `own_tool_names` are the
    team's own tools, when the miss looked them up."""

    def __init__(self, *args, own_tool_names: frozenset[str] = frozenset(),
                 capability_pinned: bool = False, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.own_tool_names = own_tool_names
        self.capability_pinned = capability_pinned


class AuthorizationFailed(CallFailure):
    """A resolved call target is refused before any money is reserved."""


class ReservationFailed(CallFailure):
    """A metered call is refused before its reservation commits."""


class GatewayFailed(CallFailure):
    """The provider did not produce a complete response or treg refused the relay."""


class RequestBody(Protocol):
    def stream(self) -> AsyncIterator[bytes]: ...

    async def read(self) -> bytes: ...


class EmptyBody:
    """The body of a call treg makes itself with nothing to send: a provider listing, a task poll."""

    async def _nothing(self) -> AsyncIterator[bytes]:
        return
        yield b""

    def stream(self) -> AsyncIterator[bytes]:
        return self._nothing()

    async def read(self) -> bytes:
        return b""


class BytesBody:
    """The body of a call treg makes itself with a small known payload: a POSTed task poll."""

    def __init__(self, data: bytes) -> None:
        self._data = data

    async def _once(self) -> AsyncIterator[bytes]:
        yield self._data

    def stream(self) -> AsyncIterator[bytes]:
        return self._once()

    async def read(self) -> bytes:
        return self._data


@dataclass(frozen=True)
class UserSnapshot:
    id: int | None
    email: str
    review_offers_off: bool = False


@dataclass(frozen=True)
class MembershipSnapshot:
    id: int | None
    user_id: int
    org_id: int
    role: str
    daily_call_cap: int
    tool_access: list | None
    project_access: list | None
    pinned_tags: dict | None
    daily_spend_cap_micro: int | None = None


@dataclass(frozen=True)
class OrgSnapshot:
    id: int | None
    slug: str
    demo: bool
    platform_overflow_disabled: bool
    budget_dims: list | None
    primary_dim: str
    daily_cap_micro: int
    autotopup_enabled: bool
    autotopup_consented_at: Any
    autotopup_threshold_micro: int
    autotopup_amount_micro: int
    autotopup_monthly_cap_micro: int
    first_call_at: Any
    autotopup_max_per_hour: int = 0
    archive_opt_out_at: Any = None   # set = the team opted out of the archive (archive.md)
    created_at: Any = None
    member_daily_spend_cap_micro: int | None = None
    own_key_fallback_disabled: bool = False
    end_users_enabled: bool = False
    end_user_providers: list[str] | None = None
    end_user_providers_off: list[str] | None = None
    end_user_daily_cap_micro: int | None = None
    end_user_calls_per_day: int | None = None
    stripe_customer_id: str | None = None
    card_on_file: bool = False
    autotopup_disabled_reason: str | None = None
    autotopup_failures: int = 0
    autotopup_last_attempt_at: Any = None
    first_free_call_at: Any = None
    on_gateway: bool = False


@dataclass(frozen=True)
class CallerSnapshot:
    membership: MembershipSnapshot
    user: UserSnapshot
    org: OrgSnapshot
    api_key_id: int | None = None
    api_key_name: str | None = None
    api_key_prefix: str | None = None
    api_key_generation: int | None = None

    @property
    def org_id(self) -> int:
        return self.membership.org_id

    @property
    def email(self) -> str:
        return self.user.email

    @property
    def role(self) -> str:
        return self.membership.role

    @classmethod
    def capture(cls, caller: Any) -> "CallerSnapshot":
        membership = caller.membership
        org = caller.org
        key = getattr(caller, "api_key", None)
        return cls(
            membership=MembershipSnapshot(
                id=membership.id,
                user_id=membership.user_id,
                org_id=membership.org_id,
                role=membership.role,
                daily_call_cap=membership.daily_call_cap,
                tool_access=(list(membership.tool_access)
                             if membership.tool_access is not None else None),
                project_access=(list(membership.project_access)
                                if membership.project_access is not None else None),
                pinned_tags=(dict(membership.pinned_tags)
                             if membership.pinned_tags is not None else None),
                daily_spend_cap_micro=membership.daily_spend_cap_micro,
            ),
            user=UserSnapshot(id=caller.user.id, email=caller.user.email,
                              review_offers_off=caller.user.review_offers_off_at is not None),
            org=OrgSnapshot(
                id=org.id,
                slug=org.slug,
                demo=org.demo,
                platform_overflow_disabled=bool(getattr(org, "platform_overflow_disabled", False)),
                budget_dims=list(org.budget_dims) if org.budget_dims is not None else None,
                primary_dim=org.primary_dim,
                daily_cap_micro=org.daily_cap_micro,
                autotopup_enabled=org.autotopup_enabled,
                autotopup_consented_at=org.autotopup_consented_at,
                autotopup_threshold_micro=org.autotopup_threshold_micro,
                autotopup_amount_micro=org.autotopup_amount_micro,
                autotopup_monthly_cap_micro=org.autotopup_monthly_cap_micro,
                autotopup_max_per_hour=int(getattr(org, 'autotopup_max_per_hour', 0) or 0),
                archive_opt_out_at=getattr(org, 'archive_opt_out_at', None),
                first_call_at=org.first_call_at,
                on_gateway=bool(getattr(org, "on_gateway", False)),
                created_at=getattr(org, "created_at", None),
                member_daily_spend_cap_micro=org.member_daily_spend_cap_micro,
                own_key_fallback_disabled=bool(getattr(org, "own_key_fallback_disabled", False)),
                end_users_enabled=bool(getattr(org, "end_users_enabled", False)),
                end_user_providers=list(getattr(org, "end_user_providers", None) or []),
                end_user_providers_off=list(getattr(org, "end_user_providers_off", None) or []),
                end_user_daily_cap_micro=getattr(org, "end_user_daily_cap_micro", None),
                end_user_calls_per_day=getattr(org, "end_user_calls_per_day", None),
                stripe_customer_id=org.stripe_customer_id,
                card_on_file=bool(getattr(org, "stripe_default_pm", None)),
                autotopup_disabled_reason=getattr(org, "autotopup_disabled_reason", None),
                autotopup_failures=int(getattr(org, "autotopup_failures", 0) or 0),
                autotopup_last_attempt_at=getattr(org, "autotopup_last_attempt_at", None),
                first_free_call_at=getattr(org, "first_free_call_at", None),
            ),
            api_key_id=key.id if key else None,
            api_key_name=key.name if key else None,
            api_key_prefix=key.safe_prefix if key else None,
            api_key_generation=key.default_generation if key else None,
        )


@dataclass(frozen=True)
class SponsoredCall:
    """What a sponsored call (`policy.on_sponsor`) knows of its caller beyond `CallerSnapshot`: the
    deny rules that apply to them, the team's capability pins (capability -> provider), the team
    facts `CallAdmissionContext` carries and the team's `source` (its first owner's
    `User.signup_source`), which decides the pools it may use. The entry point that serves sponsored
    calls reads them with the caller and may keep both up to a minute, so the call itself reads no
    team table. `route` is set on each child of a sponsored routed call: the routed endpoint it
    serves, so a pool that opens that route pays for it."""
    owner_email: str | None
    org_has_paid: bool
    deny_rules: tuple[DenyRuleView, ...] = ()
    pins: tuple[tuple[str, str], ...] = ()
    source: str = ""
    route: str | None = None


CONTROL_HEADER_PREFIX = b"x-treg-"


@dataclass(frozen=True)
class Origin:
    """Where the call came from on the network, as the entry that received it resolved it from the
    connection. An unresolved IP can be `?` from `client_ip.from_headers` or empty."""
    ip: str = ""
    asn: str = ""


@dataclass(frozen=True)
class ClientInfo:
    """What the calling software says about itself: attribution, never authorization."""
    name: str = ""
    version: str = ""
    session: str = ""
    agent: str = ""
    user_agent: str = ""
    # The invitation kinds the client declared it shows (`hints.hints_header`); None when it
    # declared nothing.
    hints: str | None = None
    mcp_client: str | None = None
    mcp_user_agent: str | None = None
    mcp_caller: str | None = None


@dataclass(frozen=True)
class CallOptions:
    """What the caller asks of treg for this call, apart from the request it relays. Each entry
    fills these from its own protocol; nothing past the entry reads a treg header."""
    meta: str | None = None
    idempotency_key: str | None = None
    end_user: str | None = None
    authorization_method: str = ""
    # The routed call's options as (lower-case `x-treg-route-*` name, value) pairs, in the order
    # sent; `x-treg-route-max-cost` also bounds a call that is not routed.
    route: tuple[tuple[str, str], ...] = ()
    run_max_cost: str | None = None
    max_age: str | None = None
    keep_reported_charge: str | None = None
    routed_async_wait_budget_s: float | None = None
    free_owned_poll_only: bool = False

    def route_option(self, name: str) -> str | None:
        wanted = name.lower()
        return next((value for key, value in self.route if key == wanted), None)


@dataclass(frozen=True)
class CallInput:
    method: str
    raw_rest: str
    # The headers relayed to the upstream; never a treg control header.
    raw_headers: tuple[tuple[bytes, bytes], ...]
    query_items: tuple[tuple[str, str], ...]
    raw_query: str
    body: RequestBody
    caller: CallerSnapshot
    origin: Origin = Origin()
    client: ClientInfo = ClientInfo()
    options: CallOptions = CallOptions()
    catalog_only: bool = False
    # The surface the call came through when it is not `/call/`: "table" (recorded on its audit row).
    surface: str | None = None
    # Set on every child call of a hub run: a child never resolves to a hub tool (no nested
    # runs, no undisclosed second price).
    child_of: str | None = None
    # Set on every child call of a routed call.
    routed_child: bool = False
    # Server-only root routed endpoint ID, distinct from the caller's routing options.
    route: str | None = None
    # Set on the one child an own-key fallback sends: it resolves on treg's key only.
    own_key_fallback: bool = False
    # Set on a sponsored call: treg's key only, no money moved, nothing recorded but its call event.
    sponsored: SponsoredCall | None = None

    def __post_init__(self) -> None:
        for name, _ in self.raw_headers:
            if name.lower().startswith(CONTROL_HEADER_PREFIX):
                raise ValueError(f"{name!r} is a treg control header; its value belongs in CallOptions "
                                 "or ClientInfo")


class FinalizationState(Enum):
    NONE = "none"
    PENDING = "pending"
    OPEN = "open"
    FINALIZING = "finalizing"
    FINALIZED = "finalized"


@dataclass
class CallContext:
    input: CallInput
    call_ref: str
    meta: Any
    idempotency: tuple[int, str] | None = None
    answer_copy: Awaitable[Media | None] | None = None
    answer_files_allowed: bool = False
    streaming_free_result: bool = False
    # The team's setup this call resolves and authorizes with (`team_config.TeamConfig`), when kept.
    team: Any = None
    target: Any = None
    marketplace: Any = None
    credentials: dict[int, Any] | None = None
    finalization: FinalizationState = FinalizationState.NONE
    # The settle decided the provider was paid nothing (`MarketplaceCall.settled_free`).
    settled_free: bool = False
    # Classified 2xx body error (`results.classify` state == "error"), used to withhold invitations.
    result_error: bool = False
    # 2xx async submission whose body still awaits a terminal result (not finished on submission).
    submission_pending: bool = False
    audited: bool = False
    cached: bool = False
    cost_micro: int | None = None
    # Set by a routed parent on each child: the child leaves its hold OPEN here instead of settling,
    # and the parent charges or releases every one at the end (route.py `_close_deferred`).
    deferred_settles: list | None = None
    # Decided once by the routed call at the root and handed to every routed child: the children
    # may take from the team's allowance (`allowance.routed_listed`, and the root marked when keyed).
    routed_allowance: bool | None = None
    # A routed parent handed a child's allowance charge to the charge writer: it stands even if
    # the request is cancelled, so the idempotency claim stays pending for the stale check.
    allowance_charged: bool = False
    # The routed call at the root, on each of its routed descendants.
    routed_root: Any = None
    # The keyed routed root's in-flight mark, which every allowance charge under it keeps.
    allowance_mark: str | None = None
    # On a routed root: some attempt under it was answered free from the archive or was not
    # settled, so its charge is no evidence of what the job costs.
    route_cost_unfit: bool = False
    # On a routed root: every attempt under it, with the credential tier its plan gave it (None:
    # read the attempt's own), so a request sent on the team's own key, failed or not, is known.
    route_attempts: list = field(default_factory=list)
    quota_admissions: set[tuple[int, str]] = field(default_factory=set)
    quota_pending: tuple[tuple[int, str], ...] = ()
    # Scalar snapshots for root request logs; never resolve a target just for telemetry.
    tool_name: str | None = None
    endpoint_id: str | None = None
    replay_of: str | None = None
    # Which review budget a review invitation took (`invite.invitation`): "main" or "extra".
    review_budget: str | None = None
    # The custom invitation a call carries (`invite.invitation`): (campaign id, host, capability).
    hint_campaign: tuple[str, str, str] | None = None
    # What its trigger learned, by the name its words use (`{days}`, `{weeks}`).
    hint_campaign_facts: dict[str, str] = field(default_factory=dict)
    provider: str | None = None
    credential_tier: str | None = None
    refused_by: str | None = None
    # A routed parent's outcome for its call event (route.py `_summarize`): identity, output,
    # served_by, tried_count, hit, verdict, check_verdict, duration_ms. Never read by money or relay.
    route_summary: dict | None = None
    # A routed call's `X-Treg-Route-Variant` once its plan is made, for a failure past that point.
    route_variant_ran: str | None = None
    routed_async_wait_started: float | None = None
    routed_attempts: int = 0
    routed_async_polls: int = 0
    routed_final_async_polls: int = 0
    routed_async_skipped_budget: int = 0
    routed_budget_exhausted: bool = False
    routed_check_pending: bool = False
    routed_check_reason: str | None = None
    # A routed parent's served child (`CallRecord.served_call_ref`): set by the router before it
    # writes the parent row; a routed `:u` upgrade's own value is read back by its parent.
    served_call_ref: str | None = None
    # sha256 of the bytes returned as `raw` with that child (`CallRecord.served_content_hash`).
    served_content_hash: str | None = None
    # The request left for the provider (the relay's `ON_SEND`, past every local check), or its
    # archived answer was served.
    # A routed parent attributes its order only to children that did (route.py `_note_call`).
    reached_provider: bool = False
    # The team's own tools, when resolution looked them up before falling through to the catalog.
    own_tool_names: frozenset[str] = frozenset()
    # The transport started writing the request to the provider (the relay's `ON_WRITE`): unlike
    # `reached_provider`, never set while the request waits for a connection or for an archive answer.
    dispatched: bool = False
    # Every 4xx the provider answered this call with, also when its body was never fully read. A
    # routed parent does not ask again after one (route.py `retry_page`).
    refusals: set[int] = field(default_factory=set)
    # An overflow aggregator relayed the provider's own answer for this call, served or not
    # (`OverflowOutcome.vendor_answered`): the provider was asked though treg never sent to it.
    overflow_vendor_answered: bool = False
    # A sponsored call the extension granted: what it was asked and its grant, until
    # `sponsor_finish` takes them, once, on every path.
    sponsorship: tuple[CallAdmissionContext, SponsorGrant] | None = None


class TrialPlace(NamedTuple):
    """A call's place in its team's trial of a provider: which counter, and when it was taken, so
    a late return cannot reach a counter of a later team given the same id."""
    org_id: int
    provider: str
    day: str
    taken_at: datetime


@dataclass(frozen=True)
class UpstreamRequest:
    method: str
    raw_headers: tuple[tuple[bytes, bytes], ...]
    query_items: tuple[tuple[str, str], ...]
    body_stream: Callable[[], AsyncIterator[bytes]]
    has_body: bool
    # JSON credential bindings are the one body rewrite the relay permits. HTTP callers expose a
    # cached read so that provider explicitly opting into that shape can inject without consuming
    # the stream twice; ordinary header/query providers leave this unset and keep streaming.
    body_read: Callable[[], Awaitable[bytes]] | None = None


@dataclass(frozen=True)
class IdempotentReplay:
    body: bytes
    status_code: int
    media_type: str
    charged_micro: int
    call_ref: str
    # `(key_hash, content_hash)` when the row dropped its own copy: the bytes are read by
    # `idempotency.resolve_archived_replay` AFTER the request's session closes (non-negotiable 3).
    archive: tuple[str, str] | None = None
    # The object holding a large answer, read by the same function at the same point.
    object_name: str | None = None
    # A completed row without inline or archive bytes points to the copy by call_ref.
    answer_copy: bool = False
    # The first answer's `X-Treg-Route-Variant`, restated on replay.
    route_variant: str | None = None


@dataclass(frozen=True)
class ResolvedTarget:
    tool: Tool
    upstream: str


@dataclass
class UpstreamResponse:
    status: int
    raw_headers: tuple[tuple[bytes, bytes], ...]
    body_stream: AsyncIterator[bytes]
    close: Callable[[], Awaitable[None]]
    spool: _SharedSpool | None = None
    truncated: bool = False
