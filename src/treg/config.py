"""Settings — read once from env/.env. Keep it tiny and explicit."""

from __future__ import annotations

from datetime import datetime

import json
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from decimal import Decimal
from functools import lru_cache
from typing import Annotated, Literal

from pydantic import AliasChoices, BaseModel, ConfigDict, Field, PositiveInt, field_validator, model_validator
from urllib.parse import urlsplit

from pydantic_settings import AWSSecretsManagerSettingsSource, BaseSettings, SettingsConfigDict

# Every hostname the hosted service has answered to. treg moved
# treg.superdesign.dev → treg.to; installed CLIs, skill.md files, .mcp.json configs and
# MCP OAuth grants exist against BOTH names, so both stay valid everywhere a host or audience is
# recognized by mcp.py's transport allow-lists, mcp_oauth's token audiences and api.py's login callback,
# regardless of which one `public_url` currently points at. That symmetry is what makes
# a TREG_PUBLIC_URL revert a complete rollback: grants and logins minted on either name survive the
# flip in either direction. Self-hosters are unaffected: these only ADD accepted names, and none of
# them resolve to a self-hosted deployment.
PUBLIC_HOST_ALIASES: tuple[str, ...] = ("treg.superdesign.dev", "treg.to")

# The subset browsers are REDIRECTED AWAY FROM (marketing pages only; see api.py's middleware).
# Deliberately one-way — only ever the pre-move name, never treg.to — so a browser that cached the
# old→new 301 can never meet a new→old redirect and loop, even while a rollback is in effect.
LEGACY_PUBLIC_HOSTS: tuple[str, ...] = ("treg.superdesign.dev",)


HINT_TEXT_MAX = 400


class HintCampaignHost(BaseModel):
    """One host a campaign speaks to: the names it is recognized by and the words it is sent."""
    model_config = ConfigDict(extra="forbid", frozen=True)

    match: tuple[str, ...] = Field(min_length=1)
    texts: tuple[str, ...] = Field(min_length=1)

    @field_validator("match")
    @classmethod
    def _names(cls, names: tuple[str, ...]) -> tuple[str, ...]:
        names = tuple(name.strip().lower() for name in names)
        if not all(names):
            raise ValueError("a host match is never empty")
        return names

    @field_validator("texts")
    @classmethod
    def _header_safe(cls, texts: tuple[str, ...]) -> tuple[str, ...]:
        texts = tuple(text.strip() for text in texts)
        for text in texts:
            if not text or len(text) > HINT_TEXT_MAX or not all(" " <= c <= "~" for c in text):
                raise ValueError(f"a hint text is 1 to {HINT_TEXT_MAX} printable ASCII characters")
        return texts


class HintCampaign(BaseModel):
    """A custom invitation (feedback.md, "Custom"): who is asked, on which calls, in which words."""
    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str = Field(pattern=r"^[a-z0-9][a-z0-9-]{0,39}$")
    clients: tuple[str, ...] = ("mcp",)
    hosts: dict[str, HintCampaignHost] = Field(min_length=1)
    capabilities: tuple[str, ...] = ()
    work: dict[str, tuple[str, ...]] = Field(default_factory=dict)
    trigger: Literal["any", "repeat_capability", "repeat_weeks"]
    team_rate: float = Field(ge=0, le=1)
    orgs: tuple[int, ...] = ()
    window_days: int = Field(default=30, ge=1, le=90)
    require_answer: bool = False
    exclude_agents: tuple[str, ...] = ()

    @model_validator(mode="after")
    def _repeat_facts(self) -> "HintCampaign":
        texts = [t for host in self.hosts.values() for t in host.texts]
        for trigger, facts in {"repeat_capability": ("{days}", "{last_day}"),
                               "repeat_weeks": ("{weeks}", "{work}")}.items():
            if self.trigger != trigger and any(fact in t for fact in facts for t in texts):
                raise ValueError(f"{' and '.join(facts)} need trigger {trigger}")
        return self

    @model_validator(mode="after")
    def _one_scope(self) -> "HintCampaign":
        weekly = self.trigger == "repeat_weeks"
        if bool(self.work) != weekly or bool(self.capabilities) == weekly:
            raise ValueError("trigger repeat_weeks names its work, any other its capabilities")
        return self

    @field_validator("work")
    @classmethod
    def _work(cls, work: dict[str, tuple[str, ...]]) -> dict[str, tuple[str, ...]]:
        for label, capabilities in work.items():
            if not re.fullmatch(r"[A-Za-z][A-Za-z ]{0,39}", label) or not capabilities:
                raise ValueError("a kind of work is a short plain name with at least one capability")
        return {label: cls._capabilities(capabilities) for label, capabilities in work.items()}

    @field_validator("exclude_agents")
    @classmethod
    def _agents(cls, agents: tuple[str, ...]) -> tuple[str, ...]:
        agents = tuple(agent.strip().lower() for agent in agents)
        if not all(agents):
            raise ValueError("an excluded agent is never empty")
        return agents

    @field_validator("capabilities")
    @classmethod
    def _capabilities(cls, capabilities: tuple[str, ...]) -> tuple[str, ...]:
        capabilities = tuple(c.strip().lower() for c in capabilities)
        if not all(capabilities):
            raise ValueError("a capability is never empty")
        return capabilities


PRIMARY_SLOT = "primary"
_SLOT_LABEL = re.compile(r"[a-z0-9][a-z0-9_-]{0,31}")


@dataclass(frozen=True)
class PlatformSlot:
    """One treg-owned account behind a provider. `slot` is the operator's label for it (the
    deployment's own `platform_key_<provider>` is `primary`), never a credential: it is what durable
    rows, buckets and telemetry name. A label survives reordering the accounts and regenerating an
    account's key; removing one retires everything created on it."""

    slot: str
    # setting name -> value; empty for the primary, whose are the fields. Credentials: never in repr.
    values: Mapping[str, str] = field(repr=False)

    def value(self, setting: str) -> str:
        return self.values.get(setting, "")


@lru_cache
def _parse_platform_pools(raw: str) -> dict[str, dict[str, dict[str, str]]]:
    """`TREG_PLATFORM_ACCOUNTS` parsed: {provider: {label: account settings}}. Every account names
    its provider's `platform_key_<provider>` and only non-empty `platform_*` settings."""
    if not raw.strip():
        return {}
    try:
        parsed = json.loads(raw)
    except ValueError:
        raise ValueError("platform_accounts must be a JSON object") from None
    if not isinstance(parsed, dict):
        raise ValueError("platform_accounts must be a JSON object")
    if len({provider.lower() for provider in parsed}) != len(parsed):
        raise ValueError("platform_accounts names a provider twice (provider names are case-insensitive)")
    pools: dict[str, dict[str, dict[str, str]]] = {}
    for provider, accounts in parsed.items():
        primary = platform_setting_name(provider)
        if not isinstance(accounts, dict) or not all(
                isinstance(label, str) and _SLOT_LABEL.fullmatch(label) and label != PRIMARY_SLOT
                and isinstance(a, dict) and a.get(primary)
                and all(isinstance(k, str) and k.startswith("platform_")
                        and isinstance(v, str) and v.strip() for k, v in a.items())
                for label, a in accounts.items()):
            raise ValueError(
                f"platform_accounts[{provider!r}] must map account labels (lowercase, not "
                f"{PRIMARY_SLOT!r}) to objects that each name {primary} and only non-empty "
                "platform_* settings")
        pools[provider.lower()] = {label: {k: v.strip() for k, v in a.items()}
                                   for label, a in accounts.items()}
        for label, account in pools[provider.lower()].items():
            for name, value in account.items():
                if name == PARTNER_SETTING:
                    _partner_name(value, f"platform_accounts[{provider!r}][{label!r}].{name}")
    return pools


def platform_setting_name(provider: str) -> str:
    """The Settings attribute holding treg's own key for `provider` — the string a `platform_setting`
    binding carries, and the only form of a platform credential that ever leaves this module."""
    return "platform_key_" + (provider or "").lower().replace("-", "_")


# An extra account's own partner name, in its `platform_accounts` entry.
PARTNER_SETTING = "platform_partner"
_PARTNER_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")


def _partner_name(value: str, where: str) -> str:
    if value and not _PARTNER_NAME.fullmatch(value):
        raise ValueError(f"{where} must be a partner name of letters, digits, '.', '_' and '-'")
    return value


@lru_cache
def _parse_platform_partners(raw: str) -> dict[str, str]:
    """`TREG_PLATFORM_PARTNERS` parsed: {provider: the name that provider knows the primary account by}."""
    if not raw.strip():
        return {}
    try:
        parsed = json.loads(raw)
    except ValueError:
        raise ValueError("platform_partners must be a JSON object") from None
    if not isinstance(parsed, dict) or not all(
            re.fullmatch(r"[a-z0-9][a-z0-9-]*", provider) and isinstance(name, str) and name
            for provider, name in parsed.items()):
        raise ValueError("platform_partners must map lowercase providers to partner names")
    return {provider: _partner_name(name, f"platform_partners[{provider!r}]")
            for provider, name in parsed.items()}


@lru_cache
def _fixed_login_codes(raw: str) -> dict[str, str]:
    """Parse `TREG_FIXED_LOGIN_CODES` (`email=sha256hex,...`) into {normalised email: code hash}.
    Malformed entries are refused by the field validator, so parsing here can trust the shape."""
    pairs = (part.split("=", 1) for part in raw.split(",") if part.strip())
    return {email.strip().lower(): digest.strip().lower() for email, digest in pairs}


@lru_cache
def _blocked_email_domains(raw: str) -> frozenset[str]:
    """Parse `TREG_BLOCKED_EMAIL_DOMAINS` once per distinct value, not per request: split on commas,
    trim, drop a leading `@` or `.` (operators paste both spellings), lowercase, drop empties. A
    dotless entry (`com`) is dropped too: the classifier walks parent domains, so a bare public
    suffix would refuse every address on earth from one typo in a dashboard field."""
    return frozenset(
        d for d in (part.strip().lstrip("@.").rstrip(".").lower() for part in raw.split(","))
        if "." in d
    )


# How treg introduces itself to a provider: on every call on its shared key (the relay's rewrite 5)
# and as the default of the clients it calls providers with, never a library's own default.
TREG_USER_AGENT = "treg/1.0 (+https://treg.to)"

# Tempo's x402 facilitator: mainnet, and the testnet one (Base Sepolia in, Moderato out).
TEMPO_X402_FACILITATORS = ("https://api.tempo.xyz/v1/x402", "https://api.tempo-dev.workers.dev/v1/x402")


_PROVIDER_NAME = re.compile(r"[a-z0-9][a-z0-9-]*")
_CAPABILITY_NAME = re.compile(r"[a-z0-9][a-z0-9_.-]*")


RANKING_TIERS = ("good", "bad")


def _parse_ranking_tiers(raw: str) -> dict[str, dict[str, str]]:
    if not raw.strip():
        return {}
    try:
        parsed = json.loads(raw)
    except ValueError:
        raise ValueError("ranking_tiers must be a JSON object") from None
    message = ("ranking_tiers must map capabilities to {\"good\": [...], \"bad\": [...]} lists of "
               'lowercase providers, each provider in one list, e.g. {"web.extract": {"good": ["a"], "bad": ["b"]}}')
    if not isinstance(parsed, dict):
        raise ValueError(message)
    out: dict[str, dict[str, str]] = {}
    for capability, tiers in parsed.items():
        if not (isinstance(capability, str) and _CAPABILITY_NAME.fullmatch(capability)
                and isinstance(tiers, dict) and set(tiers) <= set(RANKING_TIERS)):
            raise ValueError(message)
        named: dict[str, str] = {}
        for tier, providers in tiers.items():
            if not (isinstance(providers, list)
                    and all(isinstance(p, str) and _PROVIDER_NAME.fullmatch(p) for p in providers)):
                raise ValueError(message)
            for p in providers:
                if p in named:
                    raise ValueError(message)
                named[p] = tier
        out[capability] = named
    return out


class Settings(BaseSettings):
    # Most of these values are credentials: a validation error names the field, never the value.
    model_config = SettingsConfigDict(env_file=".env", env_prefix="TREG_", extra="ignore",
                                      hide_input_in_errors=True)

    @classmethod
    def settings_customise_sources(cls, settings_cls, init_settings, env_settings, dotenv_settings,
                                   file_secret_settings):
        secret_id = os.environ.get("TREG_AWS_SECRET_ID", "").strip()
        if not secret_id:
            return init_settings, env_settings, dotenv_settings, file_secret_settings
        # An ARN (arn:aws:secretsmanager:<region>:...) names its region; boto3 would otherwise read
        # AWS_DEFAULT_REGION and ignore AWS_REGION. Credentials come from the standard AWS_* variables.
        region = secret_id.split(":")[3] if secret_id.startswith("arn:") else None
        secrets_manager = AWSSecretsManagerSettingsSource(
            settings_cls, secret_id, region_name=region, case_sensitive=False, env_prefix="TREG_",
            env_nested_delimiter=None)
        return init_settings, secrets_manager, env_settings, dotenv_settings, file_secret_settings

    review_sample_rate: float = Field(default=0, ge=0, le=1)
    feedback_hint_rate: float = Field(default=0, ge=0, le=1)
    # Review invitations a team can receive per hour, whatever its call volume. Sampling decides
    # WHICH calls qualify; this decides how many of them a team is actually asked about.
    review_budget_per_hour: int = Field(default=5, ge=1)
    # Targeted review invitations (application/review_targets.py): an endpoint holding fewer than
    # `review_target_reviews` reviews in the last `review_target_window_days` (at most
    # `review_target_team_cap` counted per team) is invited more often, up to `review_target_rate`
    # when it has none. 0 = off: every call is sampled at `review_sample_rate`. A team holding
    # `review_target_team_cap` reviews of an endpoint is not invited there again; a team holding
    # none is invited at least at `review_target_new_team_rate` (0 = no such floor).
    review_target_reviews: int = Field(default=0, ge=0)
    review_target_rate: float = Field(default=1.0, ge=0, le=1)
    review_target_window_days: int = Field(default=14, ge=1)
    review_target_team_cap: int = Field(default=10, ge=1)
    review_target_new_team_rate: float = Field(default=0, ge=0, le=1)
    # Days between two review offers to one person (application/review_offers.py), one entry per
    # offer they left unanswered; past the last, no more offers. Empty = no per-person limit.
    review_offer_gap_days: tuple[int, ...] = (1, 7, 30)
    # A second hourly budget a team's invitations draw on only once `review_budget_per_hour` is
    # spent, and only for a boosted call (`review_targets.boosted`: an endpoint short of its target,
    # or a team new to it). 0 = off.
    review_target_budget_per_hour: int = Field(default=0, ge=0)
    # The share of team-MCP credentials whose `call` tool shows `prior` (a review of the caller's
    # previous call, sent along with the next one). 0 = nobody, the tool as before.
    mcp_prior_review_rate: float = Field(default=0, ge=0, le=1)
    mcp_email_deadline_rate: float = Field(default=0, ge=0, le=1)
    mcp_email_deadline_s: float = Field(default=55.0, ge=1.0, le=60.0)
    # The mark invitation: after a call on one of these capabilities (an endpoint id equal to one,
    # or ending in `.<capability>`; empty = every catalog call), sampled at `mark_hint_rate` and
    # capped per team per hour. Each text is one A/B variant, `{call_id}` filled in, chosen per
    # call; empty = the built-in text. Copy changes are configuration, not a release.
    mark_hint_rate: float = Field(default=0, ge=0, le=1)
    mark_hint_capabilities: list[str] = Field(default_factory=list)
    mark_hint_per_hour: int = Field(default=3, ge=1)
    mark_hint_texts: list[str] = Field(default_factory=list)
    # Custom invitations, a JSON list of `HintCampaign`; empty = none.
    hint_campaigns: tuple[HintCampaign, ...] = ()

    @field_validator("hint_campaigns")
    @classmethod
    def _unique_campaigns(cls, campaigns: tuple[HintCampaign, ...]) -> tuple[HintCampaign, ...]:
        if len({c.id for c in campaigns}) != len(campaigns):
            raise ValueError("hint campaign ids are unique")
        return campaigns

    ranking_tiers: str = ""
    # The shared key-value store (Redis protocol). Empty = an in-process fallback; see infra/kv.py.
    kv_url: str = ""
    # Per process: connections the store may hold, how long an operation waits for a free one
    # (inside its own deadline), and how long one may sit unused before it is closed.
    kv_max_connections: int = Field(default=100, ge=1, le=1000)
    kv_pool_wait_s: float = Field(default=0.5, gt=0, le=5)
    kv_idle_close_s: float = Field(default=60.0, ge=1, le=3600)

    org_endpoint_quota_enabled: bool = False
    org_endpoint_quota_redis_url: str = ""

    @model_validator(mode="after")
    def _org_endpoint_quota_configuration(self):
        if self.org_endpoint_quota_enabled:
            try:
                url = urlsplit(self.org_endpoint_quota_redis_url)
                valid = (url.scheme in {"redis", "rediss"} and bool(url.hostname)
                         or url.scheme == "unix" and bool(url.path))
            except ValueError:
                valid = False
            if not valid:
                raise ValueError("enabled endpoint quotas require a valid Redis quota URL")
        return self

    # Published root-call pause, rate and concurrency admission.
    org_flow_control_enabled: bool = False
    org_flow_control_refresh_s: float = Field(default=2.0, ge=0.2, le=10)
    # Limits for every Org whose key is confirmed missing; a published snapshot replaces them
    # whole (org-flow-control.md "Default limits"). None = no default for that limit.
    org_flow_control_default_max_in_flight: PositiveInt | None = Field(default=None, le=2147483647)
    org_flow_control_default_rps: float | None = Field(default=None, gt=0, le=9007199254740991)
    org_flow_control_default_burst: PositiveInt | None = Field(default=None, le=2147483647)

    @model_validator(mode="after")
    def _org_flow_control_configuration(self):
        if (self.org_flow_control_default_rps is None) != (self.org_flow_control_default_burst is None):
            raise ValueError("a default org rate needs both rps and burst")
        if (self.org_flow_control_default_max_in_flight is not None
                or self.org_flow_control_default_rps is not None) and not self.org_flow_control_enabled:
            raise ValueError("default org limits require org_flow_control_enabled")
        if self.org_flow_control_enabled:
            try:
                url = urlsplit(self.kv_url)
                valid = (url.scheme in {"redis", "rediss"} and bool(url.hostname)
                         or url.scheme == "unix" and bool(url.path))
            except ValueError:
                valid = False
            if not valid:
                raise ValueError("enabled org flow control requires a valid Redis kv_url")
        return self

    # A new suppression_key means emptying the list and adding it again (docs/context/architecture/suppression.md).
    suppression_enabled: bool = False
    suppression_key: str = ""
    suppression_refresh_s: float = Field(default=60.0, ge=5, le=600)
    suppression_max_age_s: float = Field(default=2700.0, ge=600, le=3600)
    suppression_request_max_bytes: int = Field(default=8_388_608, ge=1_048_576, le=33_554_432)
    suppression_answer_mode: Literal["off", "rehearse", "observe", "enforce"] = "off"
    suppression_answer_timeout_s: float = Field(default=10.0, ge=1, le=60)
    suppression_answer_processes: int = Field(default=2, ge=1, le=8)
    suppression_paid_refusals_per_hour: int = Field(default=20, ge=1, le=10_000)
    suppression_rehearse_percent: int = Field(default=1, ge=0, le=100)

    # Published route rules (docs/context/architecture/route-rules.md); off keeps the YAML order.
    route_rules_enabled: bool = False
    route_rules_refresh_s: float = Field(default=30.0, ge=1, le=300)
    # Segment fields read from tables by a key the request carries, such as a company's country,
    # industry and size by its domain (application/call/segment_lookup.py): tables the admin
    # publishes to the kv Redis; off records none of their fields.
    segment_lookup_enabled: bool = False
    segment_lookup_refresh_s: float = Field(default=900.0, ge=60, le=86_400)
    segment_lookup_max_bytes: int = Field(default=64_000_000, ge=1_000_000, le=256_000_000)

    @model_validator(mode="after")
    def _route_rules_configuration(self):
        if self.route_rules_enabled:
            try:
                url = urlsplit(self.kv_url)
                valid = (url.scheme in {"redis", "rediss"} and bool(url.hostname)
                         or url.scheme == "unix" and bool(url.path))
            except ValueError:
                valid = False
            if not valid:
                raise ValueError("enabled route rules require a valid Redis kv_url")
        if self.segment_lookup_enabled and not self.kv_url.startswith(("redis://", "rediss://", "unix://")):
            raise ValueError("enabled segment lookup requires a Redis kv_url")
        if self.segment_lookup_enabled and not self.call_events_hmac_secret:
            # Tables are keyed by this secret's HMAC of the domain: without it every company
            # would look unknown and match `unknown` rules.
            raise ValueError("enabled segment lookup requires call_events_hmac_secret")
        return self

    # Optional same-org admission in front of a balance session (settlement, reserve, release).
    # A lease expiry or an unavailable store still runs the database path. A reserve or release
    # with no positive org id refuses before checkout; that refusal is not an HTTP 429.
    money_admission_enabled: bool = False
    money_admission_org_ids: list[PositiveInt] = Field(default_factory=list)
    money_admission_wait_s: float = Field(default=5.0, gt=0, le=120)
    money_admission_lease_s: float = Field(default=15.0, ge=3, le=300)
    # The old Org retry floor was also used by money; retain that env spelling only here.
    money_admission_retry_after_s: int = Field(
        default=1, ge=1, le=60, validation_alias=AliasChoices(
            "TREG_MONEY_ADMISSION_RETRY_AFTER_S", "TREG_ORG_CONCURRENCY_RETRY_AFTER_S",
            "money_admission_retry_after_s"))

    # Seconds a team refused for its balance is refused again from a mark in the key-value
    # store, before any money queue or database work (money.md "The balance-empty mark"); 0 = off.
    money_empty_mark_ttl_s: int = Field(default=0, ge=0, le=10)
    # Seconds treg answers a team's calls to one catalog endpoint on its own key itself, without
    # sending them, after that key drew `own_key_credit_streak` out-of-credit answers in a row
    # (proxy-model.md "An own key out of credit"); 0 = off.
    own_key_credit_hold_s: int = Field(default=0, ge=0, le=300)
    own_key_credit_streak: int = Field(default=10, ge=2, le=1000)
    # A catalog call whose team's own key answered 401, 402, 403 or 429 (or was held out of credit)
    # is sent once more on treg's key, metered as any call there (proxy-model.md "Own-key
    # fallback"). A team turns it off in its settings (`own_key_fallback`); false = off for all.
    own_key_fallback: bool = True

    # Orgs whose eligible metered calls spend from a standing allowance instead of one hold per
    # call (money.md "Allowance"); [] = none. Needs the shared key-value store. Every listed
    # team's calls that keep their own hold are counted by reason (`treg.allowance_skips`); the
    # orgs named here also get a line of their own.
    money_allowance_org_ids: list[PositiveInt] = Field(default_factory=list)
    # Every org is on the allowance, as if listed, except `money_allowance_excluded_org_ids`.
    money_allowance_all_orgs: bool = False
    # Never on the allowance, whatever the two settings above say.
    money_allowance_excluded_org_ids: list[PositiveInt] = Field(default_factory=list)
    # A routed call's children may take from the allowance too (their parent finishes the takes):
    # for these teams, or every team on the allowance.
    money_allowance_routed_org_ids: list[PositiveInt] = Field(default_factory=list)
    money_allowance_routed_all_orgs: bool = False
    # A tagged call (`X-Treg-Meta` or a pinned token) may take from the allowance too when no tag
    # budget counts its calls (`calls_per_day`): for these teams, or every team on the allowance.
    money_allowance_tagged_org_ids: list[PositiveInt] = Field(default_factory=list)
    money_allowance_tagged_all_orgs: bool = False
    # What a refill brings the allowance counter up to, in micro-USD.
    money_allowance_chunk_micro: int = Field(default=1_000_000, ge=1, le=1_000_000_000)
    # Above 0: a refill brings the counter up to what the team took from it over this many
    # seconds instead, never below the chunk (money.md "Allowance"). 0 = always the chunk.
    money_allowance_refill_window_s: int = Field(default=0, ge=0, le=3600)
    # The most a refill sized to the team's spend brings the counter up to, in micro-USD.
    money_allowance_refill_max_micro: int = Field(default=50_000_000, ge=1, le=1_000_000_000)
    # And never more than this share of the team's balance, in percent.
    money_allowance_refill_balance_percent: int = Field(default=25, ge=1, le=100)
    # How long after a refill the counter admits calls. A hold not refilled for this long plus
    # the hold lifetime has nobody spending from it and is closed.
    money_allowance_fresh_s: int = Field(default=30, ge=1, le=3600)
    # How long finished calls wait to share one insert of their charges.
    money_allowance_linger_ms: int = Field(default=5, ge=0, le=1000)
    # How many processes may fold queued charges at once, each for its own share of the teams
    # (money.md "One place folds the queue"). 1 = one process folds for every team.
    money_allowance_fold_shards: int = Field(default=4, ge=1, le=64)
    # Per-team backpressure (money.md "Team backpressure"): a team whose queued charges the fold
    # is behind on gets at most `money_backpressure_max_in_flight` metered calls at once, the rest
    # a fast 429 `team_backpressure`, until the fold catches up. Off while every trigger is None.
    # A team's oldest queued charge has waited at least this many seconds:
    money_backpressure_oldest_s: PositiveInt | None = Field(default=None, le=86400)
    # Or the fold found a starved team's lease held by another process this many times in a row:
    money_backpressure_lease_held_skips: PositiveInt | None = Field(default=None, le=10000)
    # Or the money admission queue turned away this many of the team's reserves (its own call's
    # or its allowance refill's) inside `money_backpressure_admission_window_s`:
    money_backpressure_admission_timeouts: PositiveInt | None = Field(default=None, le=100000)
    money_backpressure_admission_window_s: int = Field(default=10, ge=1, le=600)
    # The places a team throttled by that trigger alone gets; None = `money_backpressure_max_in_flight`.
    # A team a fold list also names keeps `money_backpressure_max_in_flight`.
    money_backpressure_admission_max_in_flight: PositiveInt | None = Field(default=None, le=100000)
    money_backpressure_max_in_flight: PositiveInt = Field(default=10, le=100000)
    # How long a published list of throttled teams lives unless the fold publishes it again.
    money_backpressure_mark_ttl_s: int = Field(default=15, ge=2, le=600)
    # How often a request process reads that list, joined by every call of the process.
    money_backpressure_refresh_s: float = Field(default=2.0, ge=0.2, le=10)

    # Orgs whose untagged free platform calls take no $0 hold (money.md "holdless"); [] = none.
    holdless_free_org_ids: list[PositiveInt] = Field(default_factory=list)
    # Every org's untagged free platform calls take no $0 hold, as if listed, except
    # `holdless_free_excluded_org_ids`.
    holdless_free_all_orgs: bool = False
    # Never holdless, whatever the two settings above say.
    holdless_free_excluded_org_ids: list[PositiveInt] = Field(default_factory=list)

    # SQLite locally, Postgres in production - same code path, just swap the URL.
    database_url: str = "sqlite+aiosqlite:///./treg.db"
    # Optional SQLite / PostgreSQL datasource for explicitly opted-in, lag-tolerant reads.
    # Empty keeps read_session_maker on the existing primary pool.
    read_database_url: str = ""
    # The API and background pools' own routes to `database_url`'s database: a transaction-pooling
    # PgBouncer. Empty keeps the pool on `database_url`. SQLite has no pools and ignores them.
    api_database_url: str = ""
    background_database_url: str = ""
    # Sent as `application_name` on every PostgreSQL connection, followed by the pool or connection's
    # name on a direct one, so `pg_stat_activity` and the server log can tell this process's queries
    # from another service's. Empty = "treg".
    database_application_name: str = ""

    @field_validator("database_url", "read_database_url", "api_database_url", "background_database_url")
    @classmethod
    def _async_pg_driver(cls, v: str) -> str:
        # Some hosts inject a bare `postgres://`/`postgresql://` URL, but
        # our async engine (create_async_engine) needs the asyncpg driver. Rewrite the scheme so
        # a deployment can auto-wire the DB with no manual URL editing. No-op for sqlite / already-drivered URLs.
        if v.startswith("postgres://"):
            v = "postgresql://" + v[len("postgres://") :]
        if v.startswith("postgresql://"):
            v = "postgresql+asyncpg://" + v[len("postgresql://") :]
        return v

    @field_validator("param_check", mode="before")
    @classmethod
    def _param_check_mode(cls, value: object) -> str:
        return "refuse" if str(value).strip().lower() == "refuse" else "log"

    @field_validator("rate_limit_exempt_ips")
    @classmethod
    def _exempt_ips_parse(cls, v: str) -> str:
        from .client_ip import exempt_networks
        exempt_networks(v)  # raises ValueError on an entry that is not an address or CIDR block
        return v

    @field_validator("read_database_url")
    @classmethod
    def _read_database_driver(cls, v: str) -> str:
        if v and not v.startswith(("sqlite+aiosqlite://", "postgresql+asyncpg://")):
            raise ValueError("read_database_url must use sqlite+aiosqlite or postgresql+asyncpg, or be empty")
        return v

    @model_validator(mode="after")
    def _pooler_databases(self):
        for setting in ("api_database_url", "background_database_url"):
            url = getattr(self, setting)
            if url and not self.database_url.startswith("sqlite") and not url.startswith("postgresql+asyncpg://"):
                raise ValueError(f"{setting} must be a PostgreSQL URL")
        return self

    # Pool sizing overrides, e.g. "admin.pool_size=4,background.pool_size=12". Empty = the defaults
    # in `infra.db.POOL_SPECS`. This exists because pool sizing can only be validated in production:
    # too small and real traffic gets 503s, too large and the bulkhead is decorative, and neither is
    # visible from a test. A wrong number must be a dashboard edit, not a deploy.
    db_pool_overrides: str = ""
    # Seconds a direct primary pool keeps connections beyond its recent peak use before closing
    # them (`infra.db.trim_idle_connections`). 0 keeps them open.
    db_pool_idle_s: float = Field(default=15.0, ge=0)
    # Seconds after its last clean use during which a direct pool hands a connection out without
    # testing it first (`infra.db._test_unless_just_used`). 0 tests on every checkout.
    db_test_idle_s: float = Field(default=0.5, ge=0)

    # Keep each team's tools, credential metadata, pins and deny rules in memory, checked against the
    # team's version row on every call (multi-tenancy.md, "The team snapshot"). Turn it on only once
    # every running process, workers and scheduled jobs included, moves the version (alembic 0176 or
    # later), and off before one that does not runs again: deploy.md, "The team snapshot".
    team_config_cache: bool = False

    # `python -m treg upgrade` on PostgreSQL (docs/context/ops/deploy.md "PostgreSQL lock
    # queueing"). The lock wait stays above PostgreSQL's default `deadlock_timeout` (1 s): that is
    # when a waiting ALTER makes an ordinary autovacuum give up its lock, so a wait of exactly 1 s
    # can time out at the instant it would have won.
    migration_lock_timeout_s: float = Field(default=2.0, gt=1, le=5)
    migration_lock_retry_attempts: int = Field(default=30, ge=1, le=200)
    migration_lock_retry_pause_s: float = Field(default=2.0, ge=0, le=60)
    migration_lock_retry_budget_s: float = Field(default=600.0, gt=0)
    migration_lock_holder_check: bool = True
    migration_lock_holder_check_skip: str = ""
    migration_lock_holder_max_xact_s: float = Field(default=30.0, gt=0)

    # Fernet key (urlsafe base64, 32 bytes). Generate with `treg keygen` (see crypto.py).
    # Empty in dev means an ephemeral key is minted at startup (secrets won't survive a restart).
    secret_key: str = ""

    # Stored credentials under AWS KMS envelope encryption (infra/credential_cipher.py). The key
    # ARN lets this process read KMS-sealed values; kms_encrypt_new also seals new writes with it.
    kms_key_id: str = ""
    kms_encrypt_new: bool = False

    @model_validator(mode="after")
    def _kms_configuration(self):
        if self.kms_key_id and not self.kms_key_id.startswith("arn:aws:kms:"):
            raise ValueError("kms_key_id must be a KMS key or alias ARN")
        if self.kms_encrypt_new and not self.kms_key_id:
            raise ValueError("kms_encrypt_new requires kms_key_id")
        return self

    api_token: str = "dev-token"

    # Cross-tenant super-admin bearer (env TREG_ADMIN_TOKEN), the only credential /admin/* accepts.
    # Empty = /admin/* is closed. Keep it long + secret; it sees ALL orgs.
    admin_token: str = ""

    # Isolated-runner proof for `treg run --local` (env TREG_RUN_PROOF). A grant that would return a
    # secret the CALLER does NOT own (a shared-key tool a member may run but not read) requires this
    # value in the `X-Treg-Run-Proof` header — held ONLY by the root-installed treg-run runner, never
    # by the member. Empty = shared-key local runs are refused (owned-secret runs still work). Set it
    # on the server AND install it via `treg setup-local-run --run-proof` to enable shared local runs.
    run_proof: str = ""

    # Platform markup on a call served by a PLATFORM key, applied to the estimate at reserve time and
    # to the observed cost at settle time. 0.0 = we charge exactly what the provider charges us.
    # It lives in config (rather than being hardcoded) so turning margin on is a deploy setting, not
    # a code change — and so the ledger records the rate that was in force for each call.
    platform_margin: float = 0.0
    # The signup gift, in micro-USD (1e-6 USD): $1 buys ~1,600 catalog calls, enough for an agent to
    # get real work done before it ever sees a payment form. Granted once per verified user, when creating an eligible team.
    promo_grant_micro: int = 1_000_000
    # Upstream HTTP timeout for a relayed call (the shared httpx client). Also the base of the hold
    # reaper's cutoff: a hold older than call_timeout_s + hold_grace_s belongs to a call that can no
    # longer be settling, so the reaper returns it (see money.reap_stale_holds).
    # 180, not 30: real catalog upstreams routinely run long - BrightData sync scrapes ~20-35s, and
    # merchant routes have been observed at 9s→105s.
    call_timeout_s: int = 180
    hold_grace_s: int = 60
    # The shared upstream client's pool (bootstrap `_lifespan`). A call that cannot get a connection
    # within `upstream_pool_timeout_s` leaves as the typed 503 `upstream_busy`, not charged, instead
    # of waiting call_timeout_s; `upstream_connect_timeout_s` bounds the TCP/TLS handshake. The read
    # timeout stays call_timeout_s.
    upstream_pool_timeout_s: float = Field(default=2.0, gt=0, le=60)
    upstream_connect_timeout_s: float = Field(default=10.0, gt=0, le=60)
    upstream_max_connections: int = Field(default=1000, ge=1)
    upstream_max_keepalive_connections: int = Field(default=1000, ge=0)
    # Calls in flight per provider in this process (infra/upstream/inflight.py). `log` only logs a
    # provider past the cap; `enforce` also refuses with `upstream_busy`; `off` counts nothing.
    upstream_inflight_mode: Literal["off", "log", "enforce"] = "log"
    upstream_inflight_cap: int = Field(default=50, ge=0)
    # Spooled settlement evidence (application/call/settle.py `_spool_response`): a catalog
    # endpoint declaring `spooled_response` writes its metered 2xx body to an anonymous temp file
    # instead of RAM, reads the top-level keys its usage settles from, settles, then relays the file.
    # Per-body cap, per-process budget across concurrent spools (over it a call fails uncharged,
    # like the 8 MiB buffer), and how many bodies one process parses for evidence at once.
    # `spool_dir` empty = the system temp dir; the files are unlinked from birth.
    spool_dir: str = ""
    spool_max_bytes: int = Field(default=64 * 1024 * 1024, ge=1)
    spool_budget_bytes: int = Field(default=512 * 1024 * 1024, ge=1)
    spool_parse_concurrency: int = Field(default=2, ge=1, le=16)
    # On, a metered 2xx answer reaches the caller without the member its row's settlement reads the
    # provider's own charge from (domain/catalog/reported_charge.py), after settlement and outcome;
    # a call sending X-Treg-Keep-Reported-Charge keeps it. The archive keeps the answer whole.
    strip_reported_charge: bool = False
    # The share of its list price a provider's reported charge is, in (0, 1], by provider or by
    # endpoint id (the id wins): a reported settle on treg's key bills the charge divided by it.
    # A name not listed bills the charge as reported.
    reported_charge_list_share: dict[str, Annotated[Decimal, Field(gt=0, le=1)]] = Field(default_factory=dict)
    # On, new ledger entry ids, credit block ids and call ids are RFC 9562 version 7 (time-ordered)
    # instead of version 4 (random), still 32 hex characters (ids.py). Rows written before keep
    # their ids; both kinds live in the same columns.
    time_ordered_ids: bool = False
    # The parameter check (domain/catalog/params.py) on catalog calls and routed calls: `log` (the
    # default) relays a request that breaks a declared type, enum or range as before and logs one
    # `catalog_parameter_would_refuse` line; `refuse` answers 400 catalog_parameter_invalid before
    # any hold. Any other value reads as log.
    param_check: str = "log"
    # Fair share of a provider's concurrency on treg's own keys (domain/capacity/fair_share.py):
    # how long a call waits in line for a place before a routed job moves on and a direct call is
    # refused, not charged. 0 turns the gate off (TREG_FAIR_SHARE_WAIT_S=0).
    fair_share_wait_s: float = Field(default=2.0, ge=0, le=30)
    # With the shared store, the most places of one capped account (percent of its cap, rounded
    # up) one team holds across every process; a call over it gets `share_busy`. 0 is off.
    fair_share_team_ceiling_percent: int = Field(default=0, ge=0, le=99)
    # A shared rate window on treg's own keys (domain/capacity/rate_observe.py). `observe` asks it
    # about every platform call that goes upstream and logs its verdicts; the buckets named in
    # `provider_rate_enforce` (comma-separated, `view.rate_bucket` keys without the `#account`
    # suffix) are also refused when full. Both need a Redis TREG_KV_URL.
    provider_rate_mode: Literal["off", "observe"] = "off"
    provider_rate_enforce: str = ""

    @model_validator(mode="after")
    def _provider_rate_configuration(self):
        if self.provider_rate_enforce.strip() and self.provider_rate_mode != "observe":
            raise ValueError("TREG_PROVIDER_RATE_ENFORCE needs TREG_PROVIDER_RATE_MODE=observe")
        if self.provider_rate_mode != "off":
            try:
                url = urlsplit(self.kv_url)
                valid = (url.scheme in {"redis", "rediss"} and bool(url.hostname)
                         or url.scheme == "unix" and bool(url.path))
            except ValueError:
                valid = False
            if not valid:
                raise ValueError("TREG_PROVIDER_RATE_MODE=observe requires a valid Redis kv_url")
        return self

    # Flat bounties, not a percentage of top-ups. At 0% platform margin a percentage would be a
    # permanent share of pass-through GMV, and — unlike a flat figure — it rewards farming in
    # proportion to effort. Nobody builds a fake-account farm for $10; plenty would for 15% of an
    # uncapped balance. All figures are micro-USD (1e-6 USD), like every other amount in the system.
    # Symmetric on purpose: both sides get the same, so the offer is one sentence to explain and
    # neither party can feel like the other got the better end of it.
    referral_referrer_micro: int = 5_000_000    # $5 to the person who shared the link
    referral_referred_micro: int = 5_000_000    # $5 to the friend who signed up
    # The friend's first top-up must clear this for anything to be owed. Deliberately well above the
    # bounties themselves: below it, buying the bonus with your own card is profitable.
    referral_min_topup_micro: int = 10_000_000  # $10
    # Days between qualifying and the credit landing. This is the ONLY clawback window that exists:
    # referral credit is promotional, burns first (money._KIND_ORDER) and is typically spent within
    # days, so once granted it cannot be recovered. Short on purpose — a referral program that pays
    # in 60 days does not feel like a reward, and the exposure at these amounts is tiny.
    referral_hold_days: int = 7
    # Lifetime paid referrals per person. Anyone who wants more is an influencer, and that is a
    # conversation with a contract and a bank transfer — not a self-serve link. The refusal IS the
    # commercial conversation, the same posture as raising a daily cap.
    referral_cap: int = 20

    # Tier-4 platform keys: treg's OWN provider keys, spent on a caller's behalf and metered against
    # their prepaid balance. Read by `infra.upstream.relay.relay` through a `platform_setting`
    # binding (never copied into an org's secrets, never reachable from a local run). Naming is
    # load-bearing: the binding names the ATTRIBUTE, so `platform_key_for("tikhub")` →
    # `platform_key_tikhub` → env `TREG_PLATFORM_KEY_TIKHUB`. dataforseo's value is the base64 of
    # "login:password" (HTTP Basic) - the same bytes a pasted secret ends up as; the other two are
    # the raw key.
    platform_key_tikhub: str = ""
    platform_key_dataforseo: str = ""
    platform_key_scrapecreators: str = ""
    platform_key_virloai: str = ""  # Bearer virlo_tkn_ key; prepaid credits at $0.01, free balance on /v1/account/balance
    platform_key_unlimitedscrapers: str = ""  # x-api-key usk_ key; prepaid USD wallet, free balance on /v1/usage
    platform_key_tastelabs: str = ""  # X-API-Key taste_ key; plan credits, free balance on /v2/account
    platform_key_brightdata: str = ""
    platform_key_justoneapi: str = ""
    platform_key_serpapi: str = ""
    platform_key_moz: str = ""          # base64 of "access_id:secret_key" (HTTP Basic)
    platform_key_seranking: str = ""
    platform_key_trykitt: str = ""  # x-api-key; credits.jobCredits reports USD
    platform_key_contactout: str = ""  # raw API token; injected into the token header
    platform_key_millionverifier: str = ""  # raw key; injected as ?api=…
    platform_key_everyinfra: str = ""  # Bearer, prepaid USD, including bonus credit
    platform_key_orbisearch: str = ""  # X-API-Key; prepaid validation and enrichment credits
    platform_key_airscale: str = ""  # Bearer; monthly plan credits, charged per found contact, free POST /credits
    platform_key_bounceban: str = ""  # raw key in Authorization; prepaid verification credits
    platform_key_hunter: str = ""
    platform_key_sumble: str = ""  # Bearer; Pro monthly credits, optional vendor auto-top-up
    platform_key_moltsets: str = ""  # Bearer; shared subscription fair-use pools, no auto-top-up
    platform_key_openmart: str = ""  # Bearer; monthly subscription credits, no auto-top-up
    platform_key_harvestapi: str = ""  # X-API-Key; prepaid USD wallet
    platform_key_fetchinio: str = ""  # X-API-Key; subscription + PAYG credit balance
    platform_key_sixtyfour: str = ""  # x-api-key; monthly credits, free balance check
    platform_key_leadocean: str = ""  # x-api-key; usage is read through the free account API
    platform_key_blitzapi: str = ""  # x-api-key; monthly record allowance, free key-info balance
    platform_key_mobiusengine_jobs: str = ""  # x-api-key; prepaid USD balance, free GET /v1/balance
    platform_key_hirebase: str = ""  # x-api-key; Growth plan: monthly job allowance then per-job overage
    platform_key_getxapi: str = ""  # Bearer key; prepaid plan credits, free balance on /account/me
    platform_key_typesafe: str = ""  # Bearer key; prepaid USD, billed per input token, free model list
    platform_key_anyapi: str = ""  # X-API-Key; prepaid USD wallet, exact charge settles from costUsd
    platform_key_dropleads: str = ""  # X-API-Key; PAYG credits priced in fx.yaml
    platform_key_quickenrich: str = ""  # Bearer; monthly subscription credits, not auto-top-up
    platform_key_prospeo: str = ""  # X-KEY; Starter monthly subscription credits
    platform_key_aiark: str = ""  # X-TOKEN; monthly subscription credits with rollover
    platform_key_wiza: str = ""  # Bearer; prepaid API credits, no vendor auto-top-up
    platform_key_limadata: str = ""  # x-api-key; monthly credits with configured auto top-up
    platform_key_getleadsio: str = ""  # Bearer; pay per returned record or match
    platform_key_adyntel: str = ""  # JSON body api_key; PAYG credits, manual top-up
    platform_email_adyntel: str = ""  # JSON body email paired with the Adyntel API key
    platform_key_scrubby: str = ""  # x-api-key; prepaid verification credits
    platform_key_zerobounce: str = ""  # api_key query param; PAYG validation credits, Auto-Pay managed upstream
    platform_key_datagma: str = ""  # apiId query param; prepaid purchased credits, replenished manually
    platform_key_dropcontact: str = ""  # X-Access-Token; Growth monthly credits with carry-over
    platform_key_leadmagic: str = ""
    platform_key_lusha: str = ""
    platform_key_pdl: str = ""
    platform_key_diffbot: str = ""
    platform_key_akta: str = ""
    platform_key_apify: str = ""
    platform_key_serpstat: str = ""
    platform_key_spyfu: str = ""    # the SpyFu *secret key* alone (?api_key=…), not the id or base64 pair
    platform_key_coresignal: str = ""
    platform_key_thecompaniesapi: str = ""  # raw token — injected as "Basic {secret}" un-encoded
    platform_key_apollo: str = ""   # raw key (X-Api-Key); billed at the Basic-plan $/credit rate in fx.yaml
    # Market data. Two PAID plans billed per call, three FREE-tier keys serving capped trial pools
    # at $0 (fx.yaml kind: treg_trial - application/call/trial.py `take_place` is the
    # brake).
    platform_key_coingecko: str = ""    # PRO key (x-cg-pro-api-key); Basic $29/mo, $0.00029/credit
    platform_key_marketstack: str = ""  # access_key; the vendor counts one request per ticker, priced in fx.yaml
    platform_key_finnhub: str = ""      # FREE-tier key — trial pool, 50 calls/team/day
    platform_key_twelvedata: str = ""   # FREE Basic key (800/day TOTAL) — trial pool, 20 calls/team/day
    platform_key_tiingo: str = ""       # FREE Starter key (1,000/day total) — trial pool, 20 calls/team/day
    platform_key_financialdatasets: str = ""  # X-API-KEY; prepaid Credits with vendor auto-reload
    # Enrichment slots: fund the accounts and set the keys before naming any of these in
    # TREG_PLATFORM_PROVIDERS.
    platform_key_companyenrich: str = ""  # Bearer key
    platform_key_fundable: str = ""  # Bearer API key
    platform_key_corpoapi: str = ""      # X-API-Key; prepaid USD balance, $0.05 per paid call, 100 free on signup
    platform_key_oceanio: str = ""        # X-Api-Token; fx.yaml usd is null so tier 4 stays refused until priced
    platform_key_predictleads: str = ""   # base64 of "api_key:api_token" (HTTP Basic, like dataforseo)
    platform_key_findymail: str = ""      # Bearer key
    platform_key_anymailfinder: str = ""  # raw Authorization key; prepaid credits
    platform_key_enrow: str = ""          # x-api-key; prepaid email and phone credits
    platform_key_filtrat: str = ""        # Bearer key (ak_…); prepaid credits, a partner account
    platform_key_filtrat_finder: str = ""  # Bearer key (ak_…); Filtrat's finder, its own partner account
    platform_key_branddev: str = ""       # Bearer key
    platform_key_icypeas: str = ""        # raw key (Authorization, no Bearer)
    platform_key_leadsforge: str = ""     # Bearer key
    platform_key_firmable: str = ""       # Bearer key
    platform_key_fiber_ai: str = ""       # Fiber AI key (x-api-key header, sk_live_…)
    platform_key_tomba: str = ""          # the API key (ta_…); X-Tomba-Key header
    platform_key_tomba_secret: str = ""   # the API secret (ts_…); X-Tomba-Secret — BOTH must be set
    platform_key_trestleiq: str = ""       # raw key; exact lowercase x-api-key header
    platform_key_hlrlookup: str = ""         # JSON body api_key; prepaid lookup credits, 1 per mobile lookup
    platform_key_hlrlookup_secret: str = ""  # JSON body api_secret paired with it — BOTH must be set
    platform_key_datalegion: str = ""  # API-Key header; prepaid credits per product, no balance endpoint
    platform_key_descovo: str = ""  # Bearer key; monthly plan credits, free balance on /v1/credits
    platform_key_surfe: str = ""  # Bearer key; free balance on GET /v1/credits (totalMobile)
    platform_key_upcell: str = ""  # raw Authorization header; free balance on /v1/enrich/usageStats
    platform_key_millionphones: str = ""  # x-api-key header; plan credits, free balance on /v1/credits
    platform_key_forager: str = ""          # X-API-KEY header; monthly plan credits, free balance on /api/users/current/
    platform_key_forager_account: str = ""  # the account id bound to that key, filled into every path — BOTH must be set
    # (tomba's data routes need the header pair; TOMBA.platform_extra_setting names this second slot)
    platform_key_influencersclub: str = ""  # Bearer key (dashboard JWT); creator discovery + enrichment, fx.yaml $0.598/credit
    platform_key_leewou: str = ""  # Bearer lw_live_ key; postpaid credits under a credit limit, free balance on /v1/account/credits
    platform_key_crustdata: str = ""  # Bearer key; every call also needs the pinned x-api-version header
    platform_key_bloomberry: str = ""
    platform_key_theirstack: str = ""  # Bearer key; jobs and companies draw API credits
    platform_key_jobspipe: str = ""   # Bearer key; Builder plan, 25,000 credits a month, one per new job
    platform_key_aviato: str = ""     # Bearer key; $10 auto-top-up buys 1,000 credits
    platform_key_enrichlayer: str = ""  # Bearer; pay-as-you-go credits
    platform_key_exa: str = ""        # x-api-key; dollar-metered ($7/1k searches, $1/1k pages); settles from costDollars.total
    platform_key_tavily: str = ""     # Bearer; Search reports per-call usage, other tools settle returned results
    platform_key_search1api: str = ""  # Bearer; prepaid credits, free GET /usage balance check
    platform_key_octen: str = ""      # x-api-key; PAYG search and extraction usage settles per response
    platform_key_linkup: str = ""     # Bearer; prepaid USD balance, request-priced Search/Fetch/Research
    platform_key_agentline: str = ""  # Bearer al_live_ main key; prepaid USD wallet paying for each team sub-account
    # The secret AgentLine returned when its billing webhook was set to /team-accounts/agentline/events;
    # empty: the route answers 404.
    agentline_events_secret: str = ""
    platform_key_computesdk: str = ""  # Bearer organization key; prepaid USD credit, free balance on /api/v1/billing/balance
    platform_key_parallel: str = ""   # x-api-key; USD balance, Search/Extract settle from usage SKUs
    platform_key_you: str = ""        # X-API-Key; prepaid USD balance across You.com web APIs
    platform_key_valyu: str = ""      # X-API-Key; subscription credits shared across Valyu APIs
    platform_key_serper: str = ""     # X-API-KEY; prepaid Google search credits, exact charge in response.credits
    platform_key_searchapi: str = ""  # Bearer; monthly plan searches, one credit a call, free GET /me balance
    platform_key_bravesearch: str = ""  # X-Subscription-Token; prepaid Search requests
    platform_key_litescrape: str = ""  # Bearer; prepaid calls, free key status endpoint
    platform_key_localfalcon: str = ""  # Bearer; On-Demand subscription, $0.0032 per request (scan per grid point), no usage meter
    platform_key_keenable: str = ""   # X-API-Key; $4/1,000-request package, 10 requests/s per organization
    platform_key_olostep: str = ""    # Bearer; prepaid credits, platform price $0.002/credit
    platform_key_crawl4ai: str = ""
    platform_key_firecrawl: str = ""  # Bearer; Standard plan credits, priced at the public base-plan rate
    platform_key_scrapegraphai: str = ""  # SGAI-APIKEY; credit balance and bounded v2 web tools
    platform_key_spidercloud: str = ""   # Bearer; PAYG USD balance, only priced routes may use shared key
    platform_key_theswarm: str = ""   # x-api-key; partner plan credits with overage at $0.10; network mapper needs partner permission
    platform_key_upspring: str = ""   # Bearer upk_…; credits with month-end overage, priced at the public Starter rate
    platform_key_perplexity: str = ""    # Bearer; prepaid USD credits, no documented balance API
    platform_key_cloro: str = ""      # Bearer key (sk_live_…); Hobby metered rate $0.0004/credit; settles from X-Credits-Charged
    platform_key_vaquill: str = ""
    platform_key_queryingai: str = ""  # Bearer, credits per task or successfully extracted URL
    platform_key_mapsdata: str = ""   # Bearer key (mdk_live_…); scrapes settle from the finished job's email_count
    platform_key_minimax: str = ""    # Bearer key for MiniMax voice, image and video generation
    platform_key_fishaudio: str = ""  # Bearer key for Fish Audio speech and private voices
    # Fish API-credit lookups need the workspace selector to read the shared workspace wallet.
    # This is account metadata, not a credential and not another platform-provider slot.
    platform_fishaudio_workspace_id: str = ""
    # The /jev landing page's live demo (application/jev_xboost.py). Both empty = the demo serves the
    # bundled snapshot and refuses judge requests with 503. `jev_treg_token` is an ordinary member
    # token of a treg team the demo spends from — treg is a client of itself here, so the page's
    # receipt is a real bill. `ai_gateway_api_key` is the Vercel AI Gateway key jev answers through.
    jev_treg_token: str = ""
    ai_gateway_api_key: str = ""
    platform_key_openrouter: str = ""  # Bearer key for asynchronous routed generation
    # Capacity sweep only (ops/deploy.md); not another platform-provider slot.
    platform_openrouter_management_key: str = ""
    platform_key_replicate: str = ""  # Bearer token for official asynchronous models
    platform_key_reapi: str = ""      # Bearer key; prepaid credits at $0.001, Seedance 2.5 + image models
    platform_key_google_ai: str = ""  # x-goog-api-key; token-billed Gemini API project (image output $120/M tokens)
    platform_key_piapi: str = ""      # X-API-Key; prepaid USD balance, Seedance 2.5 less-restriction + image models
    platform_key_tinyfish: str = ""   # X-API-Key; free Search/Fetch plus Agent billed per terminal step
    # Overflow aggregators: treg-owned accounts that serve the
    # SAME vendor endpoint when our direct account is out. Env only, never a Secret row, never logged.
    # Not platform_key_* on purpose: they are a credential RUNG (platform-overflow), not a provider.
    overflow_key_orthogonal: str = ""
    overflow_key_monid: str = ""
    # off (default) | shadow | on. Shadow: on a tier-4 capacity failure, call the aggregator anyway,
    # log status/shape/cost, still return the vendor's own error and charge the caller nothing —
    # treg pays the probe, bounded by the daily budget. On: the child cycle serves the caller.
    overflow_mode: str = "off"
    overflow_daily_budget_usd: float = 20.0  # per aggregator, per UTC day; crossing it skips overflow
    # The KILL SWITCH, and the reason a key alone isn't enough: a provider serves tier 4 only if it is
    # named here AND its key is set. Empty (the default) = tier 4 is entirely off, so a deploy that
    # happens to hold a key can't start spending it by accident. `TREG_PLATFORM_PROVIDERS=""` in the
    # deployment's environment turns the whole feature off without a redeploy.
    platform_providers: str = ""
    # More treg-owned accounts behind a provider, by label (rules: `_parse_platform_pools`):
    # {"tomba": {"b": {"platform_key_tomba": "...", "platform_key_tomba_secret": "..."}}}.
    # `platform_key_<provider>` above stays the `primary` account and the only one every reader
    # outside the call path uses; the call path spreads platform calls across all of them. A provider
    # that issues one key per product names each row's account in the catalog (`platform_account`).
    platform_accounts: str = ""
    # Whether DISCOVERY steers to routed rows: `treg.<capability>` first in search, and a routed
    # parent pulled in whenever one of its children matched. `off` leaves every routed endpoint
    # callable and priced - only the steering stops. Same runtime-switch shape as
    # `platform_providers`: flip it in the dashboard, no redeploy. It exists because "does the
    # router answer well" and "should every agent be led to it by default" are separate questions,
    # and the second one is answered by traffic, not by argument.
    routed_discovery: str = "on"
    # Optional percent of routed requests on which each shared-key provider may be considered.
    # Empty leaves routing unchanged; direct calls and own-key candidates are unaffected.
    route_provider_sample_pct: str = ""
    # Routed child guards (application/call/route_health.py, docs catalog.md "Child guards").
    # `on` skips a treg-key child failing now and asks a slow one after the others; `observe`
    # records and reports the verdict without acting on it; `off` neither records nor reads.
    route_health: Literal["on", "observe", "off"] = "on"
    route_health_window_s: int = Field(default=120, ge=10, le=3600)
    route_health_min_calls: int = Field(default=5, ge=1, le=10_000)
    route_health_fail_pct: int = Field(default=50, ge=1, le=100)
    route_health_slow_pct: int = Field(default=50, ge=1, le=100)
    # While a child is failing, one routed call per this many seconds still asks it (fleet-wide
    # through the key-value store), so it can show it is back before its failures age out.
    route_health_probe_s: int = Field(default=15, ge=1, le=3600)
    # How long one child of a routed call may take before the router moves on: this floor, or twice
    # the child's measured p95 when longer, never past call_timeout_s. 0 turns the bound off.
    route_child_timeout_s: float = Field(default=30.0, ge=0, le=600)
    # The job-first answer for an agent's catalog search (application.catalog_search, the engine
    # behind /catalog/find): `v2` serves it to every caller while a judge key is set; any other
    # value serves the shipped ranker. It is also the kill switch: a bad judge is one env change
    # from off.
    search_experiment: str = "off"
    # The output experiments (application.output_experiments), as JSON:
    # {"<factor>": {"arms": {"<arm>": <weight>, ...}, "salt": "<salt>", "enabled": true}}. Only the
    # factors and arms the code names; weights sum to 100, salts differ. Empty runs none; a
    # malformed value runs none and logs why.
    output_experiments: str = ""
    # The shadow provider (application.shadow, `treg-worker shadow collect`): a candidate asked the
    # same question as served calls, after the fact and never on the request path, to measure how
    # often it answers and agrees. The JSON names the candidate's base URL and, per capability, an
    # adapter in the routing YAML's shape (domain.catalog.shadow). Empty = off; it is also the kill
    # switch. The key is the candidate's own credential, never a team's.
    shadow_provider: str = ""
    shadow_provider_key: str = ""
    # The key behind the per-team code a provider file's `client_header` asks for (relay rewrite 6):
    # on treg's shared key the call carries HMAC(this, provider + team) so the provider can split
    # usage per customer without learning who the customer is. Empty = the header is never sent;
    # rotating it gives every team a new code.
    client_id_secret: str = ""
    # The names providers know this deployment's accounts by, as JSON {provider: name}: what the
    # relay sends in the header a provider's catalog file names in `partner_header` (rewrite 8). An
    # extra account names its own as `platform_partner` in `platform_accounts`. A provider absent
    # here gets no header.
    platform_partners: str = ""
    shadow_salt: str = ""
    # Candidate calls at once, per second, and the per-call time limit.
    shadow_concurrency: int = 16
    shadow_per_second: float = 20.0
    shadow_timeout_s: float = 3.0
    # Pair rows older than this are deleted by each run.
    shadow_retention_days: int = 7
    # Judged searches one caller gets per hour in `v2` mode; past it the hour's searches answer
    # from the shipped ranker. A search is not metered, so this is the only bound on what an
    # agent in a loop can spend on the judge.
    search_judge_max_per_caller_hour: int = 300
    # The probability cut that keeps a row on a judged page (`keep`) or puts it in its top bucket
    # (`high`).
    search_judge_keep: float = 0.4
    search_judge_high: float = 0.7
    # The judge itself. Empty key = agent search serves the shipped ranker, whatever `search_experiment` says.
    typesafe_api_key: str = ""
    typesafe_model: str = "jev-latest"
    typesafe_url: str = "https://api.typesafe.ai/v1/systemone"
    # Past this the search answers from the baseline alone; the row records `judge_error=timeout`.
    typesafe_timeout_s: float = 2.5
    # How long the shared store (`kv_url`) keeps one search judgement for every process (infra/judge.py).
    # A new answer behind an unchanged model name shows only once the kept one expires. 0 turns the
    # sharing off, leaving each process its own memory; so does no `kv_url`.
    search_judge_shared_ttl_s: int = Field(default=86_400, ge=0, le=604_800)
    # Review judging (application.review_judge): reviews per Jev request, and how long one request may
    # take. It runs from a cron, so its wait is not a caller's.
    review_judge_batch: int = Field(default=25, ge=1, le=100)
    review_judge_timeout_s: float = 60.0
    # A direct call's negative review is upgraded with the call's answer in view: this many per Jev
    # request (an answer is far longer than a reason), each answer shortened to
    # this many characters (`body_view.shrink`, at least its MIN_BUDGET).
    review_judge_answer_batch: int = Field(default=5, ge=1, le=25)
    review_judge_answer_chars: int = Field(default=4000, ge=22, le=20000)
    # An answer not readable yet is tried again, backing off from an hour to a week; after this many
    # tries its review keeps the codes from its reason.
    review_judge_answer_attempts: int = Field(default=10, ge=1)
    # Off: the review judge codes from reasons only, as before the answer upgrade (its rollback switch).
    review_judge_answers: bool = True
    # Off: `useful` reviews are not coded with the praise codebook (`review_codes.PRAISE_CODES`), its
    # rollback switch. On, each run codes at most `review_judge_praise_per_run` of them, newest first,
    # from their reasons only, within the last `review_judge_praise_days`: the cap bounds the first
    # runs' backfill, and the window is what the report cards read.
    review_judge_praise: bool = True
    review_judge_praise_days: int = Field(default=28, ge=1, le=90)
    review_judge_praise_per_run: int = Field(default=1000, ge=1, le=10000)
    # Calls before this moment are never read back as their archived answer: older call rows do not
    # say whether they came through `/table/`, whose caller got a reshaped answer. A deployment that
    # had `/table/` on sets it to when the last instance of a build before `callrecord.surface`
    # finished serving: until then such an instance answers `/table/` (a retry included) without
    # recording the surface, though the column exists. Keep `review_judge_answers` off until it is set.
    review_answer_surface_since: datetime | None = None
    # "Find tools for a job" (application.catalog_find): the same judge served to PEOPLE on the
    # dashboard's Catalog page and the public /search page. Its recall is wider than the MCP
    # experiment's: the judge scores a request's candidates in parallel, so 60 costs no more wall
    # time than 30 and lets rows the lexical order ranks low (a Search Console report for "why is
    # my blog losing traffic") reach the judge at all. A person is waiting on a page that animates
    # the wait, so the timeout is looser than an agent's search. Rate limits bound anonymous use.
    find_candidates: int = 60
    find_timeout_s: float = 6.0
    # Which find answers: `v1` (endpoint recall, above), `v2` (recall by job: a unit per capability,
    # every vendor listed once the job fits; docs/context/architecture/find.md), or `shadow` (v1 is
    # served, v2 runs beside it and is only logged). One setting is the rollout and the rollback.
    find_engine: str = "v1"
    # v2's seats for the judge: jobs, representatives (a member whose own words fit better than its
    # job's card), uncatalogued endpoints, and the jobs reserved for a platform the query names.
    find_jobs: int = 25
    find_delta: int = 10
    find_raw: int = 10
    find_platform_seats: int = 8
    # The judge's confidence that no platform covers the task at or above which v2 caps the verdict
    # at closest, and calls it a catalog gap when nothing fits well.
    find_gap_min: float = 0.5
    # v2's semantic channel: card and query vectors from an OpenAI-compatible /embeddings API
    # (infra/embed.py). Empty key = the channel is off; with the default OpenRouter URL an empty key
    # falls back to treg's own OpenRouter key (`platform_key_openrouter`). Card vectors are computed
    # when a catalog is first used and cached in the archive's object store by card hash under the
    # model's name (application/find_index.py), so a new model recomputes and never mixes.
    find_embed_api_key: str = Field(default="", repr=False)
    find_embed_model: str = "voyageai/voyage-4-lite"
    find_embed_url: str = "https://openrouter.ai/api/v1/embeddings"
    find_embed_timeout_s: float = 0.8
    # The judge's probability that a find query is only a name ("google", "semrush") at or above
    # which, with no strong fit, the answer is what that platform or provider offers.
    find_name_min: float = 0.8
    # The Catalog box searches by itself when typing pauses, so one person exploring runs several
    # finds a minute; the per-deployment cap is what bounds the bill.
    find_max_per_ip_hour: int = 120
    find_max_per_hour: int = 3000
    # DEFAULT per-org, per-UTC-day limit on tier-4 spend, for a team that has not set its own
    # `Org.daily_cap_micro`. 0 = no default limit. A team may set its own figure to anything,
    # including 0 for no limit — the limit is the team's protection against a runaway agent
    # draining a balance that auto-top-up keeps refilling, and that is the team's call to make.
    # Enforced FAIL-CLOSED when one applies (unlike the soft per-user call cap): a query error
    # refuses the call rather than letting an unbounded amount out. The prepaid balance and the
    # auto-top-up monthly cap already bound what a team can spend.
    platform_daily_cap_usd: float = 0.0
    # OAuth providers whose UPSTREAM bill lands on treg's developer app rather than the connected
    # user (X moved to pay-per-use in Feb 2026: the app owner is billed per resource read / per post
    # written, whoever's token made the call). Calls through a registry connect of a provider named
    # here are metered against the org's balance — the same reserve→settle path as tier 4. Same
    # kill-switch shape as `platform_providers`: empty (the default) = those calls stay free, so a
    # deploy must OPT IN to charging (`TREG_OAUTH_BILLED_PROVIDERS=x`). BYO-app connections
    # (/oauth/start with the caller's own client_id) are never metered — their upstream bill is
    # already theirs.
    oauth_billed_providers: str = ""

    # OUR billing account's keys. Empty secret key = top-ups are off (the /billing/* endpoints 503);
    # empty webhook secret = the webhook 404s, so an unconfigured deploy exposes no unauthenticated
    # POST surface.
    stripe_secret_key: str = ""
    stripe_webhook_secret: str = ""
    ops_slack_webhook_url: str = ""
    # Enterprise SSO uses WorkOS only as a federation bridge; treg remains the account,
    # membership, session, and authorization authority. Empty keys disable setup and login.
    workos_api_key: str = ""
    workos_client_id: str = ""
    workos_webhook_secret: str = ""
    enterprise_sso_bundle_only: bool = True
    # Reusable recurring Stripe Prices, created in the matching test/live account. An unset
    # Price keeps that plan out of Checkout; no per-checkout products are created.
    enterprise_sso_only_price_id: str = ""
    enterprise_sso_bundle_price_id: str = ""
    enterprise_sso_promo_org_ids: str = ""
    # Optional deployment-specific checkout floors. Keep vendor costs and commercial policy out
    # of the portable defaults; hosted deployments set these alongside their Stripe Prices.
    enterprise_sso_only_min_price_usd: int = 0
    enterprise_sso_bundle_min_price_usd: int = 0
    # Top-up amounts, in whole USD (the ONLY place dollars appear — billing.py converts to micro-USD
    # for the ledger and to integer cents for Stripe at the boundaries, and nothing in between sees a
    # float). The $10 minimum is fee math, not policy: at 2.9% + $0.30 a $5 top-up loses 9% to fees,
    # and the referral offer's qualifying amount is $10 already.
    topup_min_usd: int = 10
    topup_default_usd: int = 10
    # Four presets plus "Other" (any whole amount ≥ min). Deliberately few and skewed big.
    topup_presets: list[int] = [10, 50, 100, 200]
    # Bonus credit on a top-up, manual or automatic, as {min_usd: percent}: the highest key ≤ the
    # amount applies. It is promotional credit (a separate block that burns first and is never
    # refundable), never purchased balance — see billing.bonus_for_topup.
    topup_bonus_tiers: dict[int, int] = {10: 0, 50: 5, 100: 10, 200: 15}
    # After each manual top-up the dashboard's preselected amount steps one preset up, but never past
    # this — the ladder nudges $10 payers toward $50 without preselecting $200 at anyone.
    topup_default_cap_usd: int = 50
    # Auto-top-up defaults, applied when an org enables it without naming its own numbers. The
    # threshold is deliberately above the $1 promo grant's tail: at agent call rates a $2 floor is one
    # burst away from empty, and an off-session charge takes seconds to land.
    autotopup_default_threshold_usd: int = 5
    autotopup_default_amount_usd: int = 20
    # Hard guardrails on the off-session charge — the difference between "convenient" and "a runaway
    # agent bills a card all night". Cap is per calendar month, cooldown is between attempts, and
    # max_attempts counts CONSECUTIVE failures before auto-top-up disables itself. The monthly cap
    # is the team's own choice and has no default (see money.md).
    # The wait after a FAILED charge. After a successful one the wait is one hour divided by the
    # team's `autotopup_max_per_hour` (default below), so a team that spends more than its refill
    # per hour is not left empty for the rest of the hour.
    autotopup_cooldown_s: int = 3600
    autotopup_default_per_hour: int = 5
    autotopup_max_attempts: int = 3

    # False stops the lines the web server and the MCP SDK write per request, which the app's own
    # `request` lines duplicate for calls (docs/context/architecture/org-traffic.md, "The server's own lines").
    access_log: bool = True
    # One `request_cpu` line per web worker and minute: the event loop's CPU by kind of request
    # (infra/request_cpu.py). It times every step of every task, so it is off until someone asks.
    request_cpu_log: bool = False
    # Sample the stacks of one web worker of the fleet, to say which code uses its event loop's CPU
    # (infra/stack_sample.py): a UTC start time such as 2030-01-31T15:00:00Z. Empty is off. Needs `kv_url`.
    stack_sample_at: str = ""
    stack_sample_s: int = 3600   # how long; more than an hour is cut to one hour
    stack_sample_hz: int = 50    # samples per second of CPU; more than 100 is cut to 100
    # Call-time SSRF guard on the proxy: resolve the upstream host and refuse an internal target. On by
    # default; the test suite disables it (its upstream is an in-process ASGI transport, not real DNS).
    proxy_ssrf_check: bool = True
    # Threads for the call-time address lookup, which runs off the event loop; one lookup per host at a time.
    ssrf_lookup_threads: int = 8
    # A caller waiting longer than this for that lookup is refused, as an unresolvable host is.
    ssrf_lookup_timeout_s: float = Field(default=10.0, gt=0, allow_inf_nan=False)

    # The archive's rollout switch (see treg/archive.py): "off" (default) | "shadow" (record +
    # learn from metered platform responses, serve nothing) | "serve" (shadow + answer eligible
    # fresh hits from the store).
    archive_mode: str = "off"
    archive_body_write: Literal["db", "both", "r2"] = "db"
    archive_change_observation_enabled: bool = True
    archive_change_observation_percent: float = Field(default=10.0, ge=0, le=100)
    archive_body_event_sample_percent: float = Field(default=1.0, ge=0, le=100)
    archive_body_read_lookup: Literal["db", "r2-first"] = "db"
    archive_body_read_result: Literal["db", "r2-first"] = "db"
    archive_body_read_terminal: Literal["db", "r2-first"] = "db"
    # Measured verdict quality the router reads under `X-Treg-Route-Decisive`
    # (infra/route_quality.py): `<prefix><capability>/routing.json` in a private bucket an
    # operator's scorer writes. Off until all five are set; the header then keeps price order.
    route_quality_endpoint: str = ""
    route_quality_bucket: str = ""
    route_quality_prefix: str = ""
    route_quality_access_key_id: str = Field(default="", repr=False)
    route_quality_secret_access_key: str = Field(default="", repr=False)
    route_quality_ttl_s: float = Field(default=900.0, gt=0)
    archive_object_store_endpoint: str = ""
    archive_object_store_bucket: str = ""
    archive_object_store_access_key_id: str = Field(default="", repr=False)
    archive_object_store_secret_access_key: str = Field(default="", repr=False)
    archive_r2_upload_concurrency: int = Field(default=8, ge=1, le=128)
    archive_r2_max_pending: int = Field(default=256, ge=1, le=4096)
    archive_r2_max_pending_bytes: int = Field(default=128 * 1024 * 1024, ge=1)
    archive_r2_timeout_s: float = Field(default=10.0, gt=0, le=120)
    archive_r2_read_timeout_s: float = Field(default=2.0, gt=0, le=120)
    archive_r2_terminal_attempts: int = Field(default=3, ge=1, le=5)

    # Private answer links are off at zero. Set 86400 for one day.
    answer_copy_ttl_s: int = Field(default=0, ge=0)

    # A 2xx retry answer (`IdempotentCall`) of this many bytes or more goes to the archive's bucket above,
    # under `retry-answers/`, instead of the row; 0 keeps every answer in the row. Startup refuses it
    # while that bucket is not configured. Set it only once every process runs a build that has it
    # (Alembic 0175). Give the bucket a lifecycle rule that deletes
    # `retry-answers/` after 2 days: nothing else deletes the object of an expired answer.
    idempotency_object_min_bytes: int = Field(default=0, ge=0)

    # Where `treg host` bodies go (application/media.py): "db" keeps them in the media row; "r2"
    # writes new uploads to the archive's bucket above (archive_object_store_*), and startup refuses
    # it while that bucket is not configured. Reads follow each row's own `object_key`, so a switch
    # either way needs no backfill. The timeout bounds a whole transfer of one file (up to 30 MB).
    media_body_write: Literal["db", "r2"] = "db"
    media_r2_timeout_s: float = Field(default=60.0, gt=0, le=600)

    # Pictures (team and user avatars, /showcase leaderboard icons and screenshots): two S3-API
    # buckets, separate from the archive's. Uploads land in the private STAGING bucket; publishing
    # copies a file to the PUBLIC bucket, which `media_base_url` serves (a custom domain such as
    # https://media.example.com). Off until endpoint, keys and both buckets are set: then uploads are
    # refused and pages show initials. With no `media_base_url`, treg serves the public bucket
    # itself at /media-files/. The endpoint must be https, except a local MinIO on localhost.
    media_store_endpoint: str = ""
    media_store_access_key_id: str = Field(default="", repr=False)
    media_store_secret_access_key: str = Field(default="", repr=False)
    media_staging_bucket: str = ""
    media_public_bucket: str = ""
    media_base_url: str = ""
    media_store_timeout_s: float = Field(default=10.0, gt=0, le=60)

    # Comma-separated: exact endpoint IDs, "capability:<prefix>" families (capability:people.),
    # or "*" for every endpoint the policy allows (the default; an operator narrows it to ids or
    # families to stage a rollout). Empty means no serving, even in serve mode - the rollback
    # lever.
    archive_serve_endpoints: str = "*"
    # Stable team/endpoint cohorts; 0 disables serving, 100 includes every team.
    archive_serve_percent: int = 100
    # Endpoints whose archived calls are each kept as one object in the archive's bucket
    # (docs/context/architecture/archive.md, "Call objects"), not in the archive's tables. The same
    # entries as above; empty, the default, is none. An endpoint that `archive_serve_endpoints` names
    # too stays in the tables, so with its "*" no endpoint is kept this way.
    call_store_endpoints: str = ""
    # What the frames of calls whose upload failed may take in the database (`callobjectpending`), over all
    # processes. Past it a call is not kept, so that an outage of storage cannot fill the primary.
    call_store_queue_max_bytes: int = Field(default=5 * 1024**3, gt=0)
    # What a metered REPEAT hit costs, as a percentage of the live price: a team's first call on a
    # question pays full price whether the vendor or the archive answered it; from its second call
    # on, a hit pays this share. 100 restores "a hit bills exactly like a live call".
    archive_hit_repeat_price_percent: int = Field(default=10, ge=0, le=100)
    # Operator freshness ceilings by exact endpoint ID; independent of vendor declarations.
    archive_serve_max_age_s: dict[str, PositiveInt] = Field(default_factory=dict)
    # Bodies above this size are hash-counted but never stored (skipped whole, not truncated):
    # the archive is for API JSON answers, not downloads. Statistics still record size_bytes.
    archive_max_body_bytes: int = 2_000_000
    # A request body above this size is kept on its archive key as a sha256 and a size only. The
    # key hash is taken from the caller's body, so a hit still answers.
    archive_max_request_body_bytes: int = Field(default=64 * 1024, ge=0)
    # What happens to an endpoint WITHOUT a judged `cache:` field: "transient" keeps every answer
    # body as short-lived cache; "forbidden" is the keep-nothing posture. A judged forbidden (a
    # licence that was read and says no) is always respected, and actions are never stored, whatever
    # this says.
    archive_default_policy: str = "transient"
    # Comma-separated provider ids whose answers this deployment never keeps: each of their
    # endpoints loads as `cache: forbidden` and `response_retention: forbidden`, whatever its
    # catalog row says. Read when the catalog loads, so a change takes a restart.
    no_cache_providers: str = ""
    # The pruner (profit-shaped: a stored body is inventory, and inventory that cannot sell goes
    # first). Runs whenever the archive records (shadow or serve); 0 batch disables it.
    archive_prune_interval_s: int = 3600
    archive_prune_batch: int = 500             # bodies stripped per pass, the load bound
    archive_prune_keep_versions: int = 2       # newest N bodies kept on servable keys
    archive_prune_min_age_days: int = 7        # servable bodies younger than this are never touched
    # Row retention (`treg-worker archive retain`, application/archive_retention.py): deletes whole
    # keys nobody asked for in `archive_retention_days`, with their snapshots, marks and orphaned
    # objects. Off by default; the command's `--dry-run` counts what it would delete either way.
    archive_retention_enabled: bool = False
    archive_retention_days: int = 30
    archive_retention_batch: int = 1000        # key ids per batch (an id range, not a row count)
    archive_retention_pause_s: float = 2.0     # sleep between batches
    archive_retention_max_seconds: int = 600   # time budget per run; the next run resumes
    archive_retention_max_keys: int = 200_000  # keys deleted per run at most; the next run resumes
    # A pending object is deleted only once recorded this long ago: longer than a recorder's
    # check-that-the-object-exists to commit window and its upload budget.
    archive_retention_object_grace_s: int = 900

    # Call record retention (PostgreSQL, docs/context/architecture/data-model.md): a week partition
    # of `callrecord` whose rows are all older than this many days is dropped, one per run
    # of `treg-worker usage rollup`. 0 keeps every week. With `old_calls_url`, a week stays until its copy
    # there is found equal; without, its calls are lost, which the second setting must allow.
    callrecord_retention_days: int = 0
    callrecord_retention_without_copy: bool = False

    # Old call records (docs/context/architecture/old-calls.md): calls made before UTC midnight
    # `old_calls_after_days` days ago are read from a ClickHouse table with the columns of
    # `callrecord`, through its HTTP interface. Empty = every call is read from this database.
    old_calls_url: str = ""
    old_calls_user: str = ""
    old_calls_password: str = ""
    old_calls_after_days: int = 0
    # That table has `callrecord.request_text`, nullable, and the login may read it. Off, it is not named.
    old_calls_request_text: bool = False
    # Where `treg-worker catalog stats` counts calls: this database, or the ClickHouse of
    # `old_calls_url`. `compare` keeps counting here and prints how the other differs.
    catalog_stats_source: Literal["postgres", "compare", "clickhouse"] = "postgres"
    # Likewise where `treg-worker usage rollup` reads the calls it adds up.
    usage_rollup_source: Literal["postgres", "clickhouse"] = "postgres"

    @model_validator(mode="after")
    def _old_calls_configuration(self):
        if not self.old_calls_url:
            if self.catalog_stats_source != "postgres":
                raise ValueError("catalog_stats_source needs old_calls_url")
            if self.usage_rollup_source != "postgres":
                raise ValueError("usage_rollup_source needs old_calls_url")
            if self.old_calls_after_days:
                raise ValueError("old_calls_after_days needs old_calls_url")
            if self.old_calls_request_text:
                raise ValueError("old_calls_request_text needs old_calls_url")
            return self
        try:
            url = urlsplit(self.old_calls_url)
            valid = (url.scheme in {"http", "https"} and bool(url.hostname)
                     and "@" not in url.netloc and not url.query)
        except ValueError:
            valid = False
        if not valid:
            raise ValueError("old_calls_url must be an http(s) address without a login or a query")
        if self.old_calls_after_days < 1 or not self.old_calls_user:
            raise ValueError("old_calls_url needs old_calls_user and old_calls_after_days of at least 1")
        if 0 < self.callrecord_retention_days < self.old_calls_after_days:
            raise ValueError("callrecord_retention_days drops calls that old_calls_after_days still "
                             "reads from this database: keep at least as many days")
        return self

    # The tool hub (docs/context/architecture/hub.md): tools a maker publishes, made of other tools.
    hub_enabled: bool = False
    # Web Arena is shown only after reviewed tests exist for all live tasks.
    web_arena_enabled: bool = False
    web_arena_jev_user_daily_cap: int = 20
    web_arena_jev_ops_daily_cap: int = 1000
    web_arena_fact_model: str = "openai/gpt-4o-mini"
    # With the hub on, a comma-separated list of team slugs that may use it; EMPTY means every team.
    hub_teams: str = ""
    # Sign-in emails who may use the hub in ANY team they work in, beside `hub_teams`. Either list
    # lets a reader in; both empty means every team.
    hub_users: str = ""
    # `/table/<tool id>`: the same call as `/call/`, answered as rows and columns (for the Google
    # Sheets add-on). Off by default; with it on, `table_teams` / `table_users` limit it the same
    # way `hub_teams` / `hub_users` limit the hub, and both empty means every team.
    table_enabled: bool = False
    table_teams: str = ""
    table_users: str = ""
    # The redirect URIs of "treg for Sheets" (the add-on's OAuth client `treg-sheets`), comma-separated
    # and matched exactly: one per Apps Script project (`.../macros/d/<script id>/usercallback`). A new
    # script id is a setting, not a code change. Empty = the client does not exist.
    sheets_redirect_uris: str = ""
    # The client secret of "treg for Microsoft 365 Copilot" (OAuth client `treg-m365-copilot`), the
    # same value entered in that agent's Microsoft OAuth registration. Empty = the client does not
    # exist.
    m365_client_secret: str = ""
    # The vendor console's OAuth client (`treg-vendor-console`): a separate service where API vendors
    # sign in with their treg account to apply for a listing. Its secret, and its one redirect URI
    # (matched exactly). Either empty = the client does not exist.
    vendor_console_client_secret: str = ""
    vendor_console_redirect_uri: str = ""

    # Agent payments (docs/context/architecture/agent-payments.md): a caller with no treg
    # credential pays a catalog call with MPP (Tempo charge) or x402 (`exact`). Off by default.
    # Each rail has its own switch; a rail that is on needs its recipient address. Testnet defaults
    # throughout.
    agent_payments_enabled: bool = False
    agent_payments_mpp_enabled: bool = False
    agent_payments_x402_enabled: bool = False
    # Binds MPP challenge ids (HMAC). Required when the feature is on; never reuse another secret.
    agent_payments_secret: str = ""
    # MPP realm; empty means the host of `public_url`.
    agent_payments_realm: str = ""
    # The smallest amount one payment may carry. A cheaper call buys this much credit and the
    # payer's next calls draw on it. Integer micro-USD.
    agent_payments_min_payment_micro: int = Field(default=50_000, ge=1)
    # treg's fee on each settled payment, in basis points (100 = 1%). The payment is raised so the
    # credit after the fee still covers the call; the fee is never credited.
    agent_payments_fee_bps: int = Field(default=0, ge=0, le=5_000)
    # A payment treg does not settle (it draws credit, or proves a poll) stays cashable until it
    # expires, so only one expiring within this many seconds may do so; a longer one is settled.
    agent_payments_credit_proof_max_s: int = Field(default=150, ge=30, le=3600)
    # How long an MPP challenge is valid; standard clients cap the signed transfer's expiry by it.
    agent_payments_mpp_challenge_ttl_s: int = Field(default=120, ge=30, le=3600)
    agent_payments_tempo_recipient: str = ""
    agent_payments_tempo_chain_id: int = 42431          # Tempo Moderato testnet; 4217 is mainnet
    agent_payments_tempo_rpc_url: str = ""              # empty: the chain's public RPC
    # Tempo's hosted RPC (tempo.xyz/console) API key, sent as a header to the RPC URL above.
    agent_payments_tempo_rpc_api_key: str = ""
    agent_payments_tempo_currency: str = ""             # empty: the chain's default TIP-20 USD token
    agent_payments_x402_pay_to: str = ""
    agent_payments_x402_network: str = "eip155:84532"   # Base Sepolia; eip155:8453 is Base mainnet
    agent_payments_x402_asset: str = "0x036CbD53842c5426634e7929541eC2318f3dCF7e"  # Base Sepolia USDC
    agent_payments_x402_asset_name: str = "USDC"        # the token's EIP-712 domain name
    agent_payments_x402_asset_version: str = "2"
    agent_payments_x402_facilitator_url: str = "https://x402.org/facilitator"
    agent_payments_x402_max_timeout_s: int = Field(default=120, ge=10, le=3600)
    agent_payments_x402_rpc_url: str = ""               # empty: the network's public RPC (testnet only)
    # Which head the reconciler trusts a transfer at. `finalized`: no reorg can undo it.
    agent_payments_x402_block_tag: Literal["latest", "safe", "finalized"] = "finalized"
    # A Coinbase Developer Platform API key, for its facilitator (mainnet). Both empty: no auth,
    # which the public testnet facilitator accepts. The secret is the Ed25519 key (base64) or a
    # legacy EC PEM key.
    agent_payments_x402_cdp_api_key_id: str = ""
    agent_payments_x402_cdp_api_key_secret: str = ""
    # Tempo's x402 facilitator settles USDC on Base and pays the same amount out on Tempo to this
    # address. Set: x402 uses Tempo's facilitator; `..._x402_pay_to` is its Base deposit address.
    agent_payments_x402_tempo_settlement: str = ""
    # Its API key (scope `mpp:write`). Empty: `agent_payments_tempo_rpc_api_key`.
    agent_payments_x402_tempo_api_key: str = ""
    # Nano (`nano:mainnet`, exact): the payer sends XNO to `pay_to`; treg reads the block from
    # `node_url` and credits it once. Prices stay micro-USD, converted at `xno_per_usd` (e.g. "1.25").
    agent_payments_nano_enabled: bool = False
    agent_payments_nano_pay_to: str = ""
    agent_payments_nano_node_url: str = ""
    agent_payments_nano_xno_per_usd: str = ""
    # How long a Nano challenge's order is valid for a send block.
    agent_payments_nano_challenge_ttl_s: int = Field(default=600, ge=60, le=3600)
    # Where settled payments land. `wallet`: the recipient addresses above are treg's own wallet.
    # `stripe`: they are Stripe crypto deposit addresses (`treg-worker agentpay stripe-address`);
    # payments are whole cents and the worker records each one as a Stripe PaymentIntent.
    agent_payments_settlement: Literal["wallet", "stripe"] = "wallet"
    # The Stripe account settlement `stripe` uses, when it is not the one `stripe_secret_key` opens
    # (stablecoin acceptance is enabled per account). Empty: `stripe_secret_key`.
    agent_payments_stripe_secret_key: str = ""
    # A `settling` payment younger than this is left to the request that started it.
    agent_payments_reconcile_min_age_s: int = Field(default=300, ge=60)
    # A `settling` payment older than this is counted as stuck in each reconcile result.
    agent_payments_stuck_after_s: int = Field(default=3600, ge=300)
    # Requests carrying a payment credential, per client IP per minute: each one costs a
    # signature check, and an x402 one a facilitator request.
    agent_payments_max_payments_per_ip_minute: int = Field(default=30, ge=1)
    # Payment checks per minute across every client: each one may cost an RPC or facilitator call.
    agent_payments_max_verifications_minute: int = Field(default=600, ge=1)
    # Keyless requests with no payment, per client IP per minute: each one is priced.
    agent_payments_max_quotes_per_ip_minute: int = Field(default=120, ge=1)
    # A team's end users (docs/context/architecture/end-user-connections.md): how many one team may
    # hold, and how many connect links one team may make per minute.
    # `end_user_paused_providers`: comma-separated provider ids no team's end users may connect or be
    # called through, whatever the team's own list says. Teams' own connections are unaffected.
    end_user_paused_providers: str = ""
    # A team created from now on starts with Managed Auth on and these providers allowed; a team
    # that existed before keeps what it had. Empty: new teams start with it off.
    end_user_default_providers: str = (
        "google-search-console,google-analytics,google-tag-manager,google-business-profile")
    end_users_max_per_team: int = Field(default=10_000, ge=1)
    end_user_links_per_team_minute: int = Field(default=60, ge=1)

    @property
    def agent_payments_stripe_key(self) -> str:
        return self.agent_payments_stripe_secret_key or self.stripe_secret_key

    @property
    def agent_payments_x402_tempo_key(self) -> str:
        return self.agent_payments_x402_tempo_api_key or self.agent_payments_tempo_rpc_api_key

    def check_agent_payments(self) -> None:
        """Refuse to configure the payment rails with one error naming every problem. Called where
        the rails are configured, never from `Settings()`: the payment settings live in a shared
        environment group, and a process that runs no payment code must not fail on a missing or
        incomplete one. A value of the wrong type still fails `Settings()` everywhere."""
        if problems := self.agent_payments_problems():
            raise ValueError("agent payments cannot start: " + "; ".join(problems))

    def agent_payments_problems(self) -> list[str]:
        """Every payment setting that is malformed, and, with the feature on, every one the enabled
        rails are missing or get wrong."""
        problems = []
        for name in ("agent_payments_tempo_recipient", "agent_payments_x402_pay_to",
                     "agent_payments_tempo_currency", "agent_payments_x402_asset",
                     "agent_payments_x402_tempo_settlement"):
            value = getattr(self, name)
            if value and not re.fullmatch(r"0x[0-9a-fA-F]{40}", value):
                problems.append(f"TREG_{name.upper()} as a 0x-prefixed 20-byte address")
        if bool(self.agent_payments_x402_cdp_api_key_id) != bool(self.agent_payments_x402_cdp_api_key_secret):
            problems.append("both TREG_AGENT_PAYMENTS_X402_CDP_API_KEY_ID and _SECRET, or neither")
        if self.agent_payments_enabled:
            problems += self._agent_payments_missing()
        return problems

    def _agent_payments_missing(self) -> list[str]:
        coinbase = "https://api.cdp.coinbase.com/platform/v2/x402"
        base_usdc = "0x833589fcd6edb6e08f4c7c32d4f71b54bda02913"
        problems = []
        if len(self.agent_payments_secret) < 32:
            problems.append("TREG_AGENT_PAYMENTS_SECRET of 32+ characters")
        mpp, x402 = self.agent_payments_mpp_enabled, self.agent_payments_x402_enabled
        nano = self.agent_payments_nano_enabled
        if not (mpp or x402 or nano):
            problems.append("TREG_AGENT_PAYMENTS_MPP_ENABLED, TREG_AGENT_PAYMENTS_X402_ENABLED or "
                            "TREG_AGENT_PAYMENTS_NANO_ENABLED")
        stripe = self.agent_payments_settlement == "stripe"
        if nano:
            for name in ("agent_payments_nano_pay_to", "agent_payments_nano_node_url",
                         "agent_payments_nano_xno_per_usd"):
                if not getattr(self, name):
                    problems.append(f"TREG_{name.upper()}")
            if stripe:
                problems.append("TREG_AGENT_PAYMENTS_SETTLEMENT=wallet (Nano does not settle to Stripe)")
        if stripe and not self.agent_payments_stripe_key:
            problems.append("TREG_AGENT_PAYMENTS_STRIPE_SECRET_KEY or TREG_STRIPE_SECRET_KEY (settlement stripe)")
        if mpp:
            if not self.agent_payments_tempo_recipient:
                problems.append("TREG_AGENT_PAYMENTS_TEMPO_RECIPIENT")
            if self.agent_payments_tempo_rpc_api_key and not self.agent_payments_tempo_rpc_url:
                problems.append("TREG_AGENT_PAYMENTS_TEMPO_RPC_URL (the hosted RPC its API key is for)")
            if stripe and not self.agent_payments_tempo_currency:
                problems.append("TREG_AGENT_PAYMENTS_TEMPO_CURRENCY (a token Stripe accepts)")
        x402_mainnet = self.agent_payments_x402_network == "eip155:8453"
        tempo_facilitator = bool(self.agent_payments_x402_tempo_settlement)
        if x402:
            if not self.agent_payments_x402_pay_to:
                problems.append("TREG_AGENT_PAYMENTS_X402_PAY_TO")
            if tempo_facilitator:
                url = self.agent_payments_x402_facilitator_url.rstrip("/")
                if url not in TEMPO_X402_FACILITATORS:
                    # The Tempo API key goes only to Tempo's own host.
                    problems.append("TREG_AGENT_PAYMENTS_X402_FACILITATOR_URL one of "
                                    + ", ".join(TEMPO_X402_FACILITATORS) + " (a Tempo settlement address)")
                if not self.agent_payments_x402_tempo_key:
                    problems.append("TREG_AGENT_PAYMENTS_X402_TEMPO_API_KEY or "
                                    "TREG_AGENT_PAYMENTS_TEMPO_RPC_API_KEY (Tempo's facilitator)")
                if self.agent_payments_x402_cdp_api_key_id:
                    problems.append("no TREG_AGENT_PAYMENTS_X402_CDP_API_KEY_ID with Tempo's facilitator")
            elif x402_mainnet and not self.agent_payments_x402_cdp_api_key_id:
                problems.append("TREG_AGENT_PAYMENTS_X402_CDP_API_KEY_ID and _SECRET (Base mainnet)")
            if x402_mainnet and not tempo_facilitator and not self.agent_payments_x402_rpc_url:
                # Money decisions read the chain; the public endpoint is rate-limited and unpinned.
                # Through Tempo's facilitator they read the facilitator's answer instead.
                problems.append("TREG_AGENT_PAYMENTS_X402_RPC_URL (a paid Base mainnet RPC)")
            if x402_mainnet and self.agent_payments_x402_asset.lower() != base_usdc:
                problems.append(f"TREG_AGENT_PAYMENTS_X402_ASSET={base_usdc} (Base mainnet USDC)")
            if (self.agent_payments_x402_asset.lower() == base_usdc
                    and self.agent_payments_x402_asset_name != "USD Coin"):
                problems.append('TREG_AGENT_PAYMENTS_X402_ASSET_NAME="USD Coin" (Base mainnet USDC)')
        if (self.agent_payments_x402_cdp_api_key_id
                and self.agent_payments_x402_facilitator_url.rstrip("/") != coinbase):
            # The key signs each request for Coinbase's host and path; no other facilitator reads it.
            problems.append(f"TREG_AGENT_PAYMENTS_X402_FACILITATOR_URL={coinbase} (a CDP API key)")
        if mpp and x402 and (self.agent_payments_tempo_chain_id == 4217) != x402_mainnet:
            problems.append("one network kind: Tempo and Base both mainnet or both testnet")
        return problems

    mcp_skills_enabled: bool = False

    # The index of a public skill site (`https://<host>/skills/index.json`). Set, `catalog search`
    # may name one of its skills, `catalog get <skill>` reads it, and `/catalog/skills` lists them.
    public_skills_url: str = ""

    # Browser-only OAuth/MCP test harness. It handles real grants and therefore belongs on local
    # and staging deployments, not on the public product surface. Explicitly enable it where an
    # engineer is testing the protocol end to end.
    connect_demo_enabled: bool = False

    # treg's own public base URL — used to build the OAuth callback (must be whitelisted in the
    # provider's OAuth app). Self-hosting? Set TREG_PUBLIC_URL to your deployment's URL.
    public_url: str = "https://treg.to"
    public_host_aliases: tuple[str, ...] = ()
    # A second port the server also listens on. Set, the super-admin routes (`/admin/...`) answer
    # only on connections accepted there, so a deployment that never publishes it keeps them off
    # the internet. Unset, they answer on the one port.
    admin_port: int | None = Field(default=None, ge=1, le=65535)

    @field_validator("public_host_aliases")
    @classmethod
    def _public_host_aliases_shape(cls, hosts: tuple[str, ...]) -> tuple[str, ...]:
        normalized = tuple(dict.fromkeys(h.lower().rstrip(".") for h in hosts))
        if any(not re.fullmatch(r"[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?", h)
               or ".." in h for h in normalized):
            raise ValueError("public_host_aliases must contain hostnames without schemes, paths or ports")
        return normalized

    # A connect started on one of `public_host_aliases` may use a different registered OAuth app:
    # {"<alias>": {"<app>": {"client_id": "...", "client_secret": "..."}}}, where <app> names a
    # TREG_<APP>_CLIENT_ID / TREG_<APP>_CLIENT_SECRET pair (`instagram`, `meta`, ...).
    oauth_host_apps: dict[str, dict[str, dict[str, str]]] = {}

    @model_validator(mode="after")
    def _oauth_host_apps_shape(self) -> Settings:
        for host, apps in self.oauth_host_apps.items():
            for app, creds in apps.items():
                if not hasattr(self, f"{app}_client_id") or not hasattr(self, f"{app}_client_secret"):
                    raise ValueError(f"oauth_host_apps app {app!r} has no {app}_client_id setting")
                if set(creds) != {"client_id", "client_secret"} or not all(creds.values()):
                    raise ValueError(f"oauth_host_apps {host!r} {app!r} needs a client_id and a client_secret")
        return self

    # Proof to OpenAI's plugin directory that we control this domain. The portal generates a token
    # and fetches it from /.well-known/openai-apps-challenge; that endpoint must return THAT token
    # and nothing else — not JSON, not a list. Empty (the default) leaves the route 404, which is the
    # right answer for every deployment that is not ours.
    openai_apps_challenge: str = ""

    # Human login via GitHub OAuth (dashboard sessions). Create a GitHub OAuth App with callback
    # <public_url>/auth/github/callback and set these; empty disables the GitHub button.
    github_client_id: str = ""
    github_client_secret: str = ""

    # Signs the session cookie (HMAC). Falls back to secret_key if unset. Set a real value in prod.
    session_secret: str = ""
    # Overridable for tests; real GitHub by default.
    github_authorize_url: str = "https://github.com/login/oauth/authorize"
    github_token_url: str = "https://github.com/login/oauth/access_token"
    github_api_url: str = "https://api.github.com"
    github_device_code_url: str = "https://github.com/login/device/code"
    # `treg login --github` (GitHub's device flow). GitHub caps code submissions at 50 an hour per
    # app, so a separate OAuth app with Device Flow enabled can carry it; empty = github_client_id,
    # whose app must then have Device Flow enabled. The device flow sends no client secret.
    github_device_client_id: str = ""
    # A terminal sign-in passes no browser check, so a new account's signup credit rests on the
    # GitHub account's age: younger than this many days signs in without the credit. 0 = any age.
    github_device_min_account_age_days: int = Field(default=30, ge=0)

    # Human login via Google OAuth (dashboard sessions). Create a Google "web" OAuth client with an
    # authorized redirect of <public_url>/auth/google/callback; empty disables the Google button.
    # The SAME client also backs registry connects (oauth_providers.py) — Search Console, Analytics,
    # Ads, Business Profile — which consent through <public_url>/oauth/callback. Register both
    # redirect URIs on it. Login asks for openid/email/profile; a connect asks only for the scopes
    # its capability needs, so the two never share a consent screen.
    google_client_id: str = ""
    google_client_secret: str = ""
    # Offer Google One Tap on the homepage to signed-out desktop visitors in the `test` arm of the
    # PostHog flag `google-one-tap`. The client above must list <public_url> as an authorized
    # JavaScript origin first; without it Google shows no prompt.
    google_one_tap: bool = False
    # Product analytics (dashboard onboarding + Try-it). Empty key = OFF, so self-hosted treg instances
    # send nothing — only a deployment that sets TREG_POSTHOG_KEY reports. The key is a PUBLIC posthog
    # ingestion key (safe to expose to the browser); host defaults to EU cloud.
    posthog_key: str = ""
    posthog_host: str = "https://eu.i.posthog.com"
    # Where BROWSERS send analytics, when it differs from `posthog_host`: a first-party proxy such as
    # PostHog's managed reverse proxy. Blockers drop requests to PostHog's own domains, so a page that
    # talks to them directly loses its blocker-using visitors. Server-side capture and the install
    # script keep `posthog_host`; nothing blocks them. Empty = browsers use `posthog_host`.
    posthog_browser_host: str = ""

    # Share of browser Content-Security-Policy violation reports sent to PostHog's CSP endpoint
    # (`sample_rate`); each report is an ingested event. Reports go only where `posthog_key` is set.
    csp_report_sample_rate: float = Field(default=0.05, ge=0, le=1, allow_inf_nan=False)

    @property
    def posthog_page_host(self) -> str:
        return (self.posthog_browser_host or self.posthog_host).rstrip("/")
    # CLIs below it are told they are no longer supported (client_notice.py); older ones are told about
    # cli_stable_version when it names a release. Empty = no such floor.
    cli_min_version: str = ""
    # The share of callers whose Python CLI is too old to print the notice header and who find a
    # `treg update` row at the end of their search results instead (client_notice.legacy_search_row).
    cli_legacy_search_notice_percent: int = Field(default=0, ge=0, le=100)
    # The share of signed-in people on such a CLI whose first catalog search in seven days is refused
    # with "run `treg update`" (application/legacy_cli.py). 0 = off.
    cli_legacy_search_refusal_percent: int = Field(default=0, ge=0, le=100)
    # The binary CLI's release channels (application/cli_releases.py). `/cli/latest` answers the stable
    # channel with cli_stable_version and the beta channel with cli_beta_version; an empty one is
    # answered from the newest matching GitHub release of cli_release_repo. Archives are fetched from
    # cli_download_base_url with `{version}` filled in.
    cli_stable_version: str = ""
    cli_beta_version: str = ""
    cli_release_repo: str = "superdesigndev/treg"
    cli_download_base_url: str = "https://github.com/superdesigndev/treg/releases/download/v{version}"
    # A second copy of each release's files (.github/workflows/cli-mirror.yml), `{version}` filled in
    # the same way, which installers and `treg update` try when the first fails. Empty = no mirror.
    cli_mirror_base_url: str = ""
    # The share of new installs `/install.sh` sends to the binary CLI (docs/context/interface/cli-binary.md).
    cli_binary_install_percent: int = Field(default=0, ge=0, le=100)
    # The share of Python CLIs `/install.sh` moves to the binary when it runs over one (`treg update`).
    cli_binary_migrate_percent: int = Field(default=0, ge=0, le=100)
    # The share of successful `call` commands `/cli/events` relays (docs/context/interface/cli-binary.md).
    cli_call_event_sample_percent: float = Field(default=10.0, ge=0, le=100)
    # `tool_called` events sent to PostHog in full per user and UTC day, and per session after each
    # search; the rest are sent at this percent (docs/context/architecture/data-model.md, "Call sampling").
    tool_called_full_limit: int = Field(default=100, ge=0)
    tool_called_sample_percent: float = Field(default=1.0, ge=0, le=100)
    # The share of routine review and feedback `hint_attached` and rendered `mcp_hint_rendered` events sent.
    hint_event_sample_percent: float = Field(default=1.0, ge=0, le=100)
    # The share of successful `mcp_balance_called` events sent; refusals and errors stay in full.
    mcp_balance_event_sample_percent: float = Field(default=1.0, ge=0, le=100)
    mcp_answer_rendered_sample_percent: float = Field(default=1.0, ge=0, le=100)
    mcp_answer_rendered_large_sample_percent: float = Field(default=10.0, ge=0, le=100)
    # Call events (call_events.py, docs/context/architecture/call-events.md): one structured,
    # pseudonymous event per catalog call, POSTed in batches to an HTTP stream (a Cloudflare
    # Pipelines stream writing an Iceberg table). OFF unless the URL and the HMAC secret are both
    # set; the token is sent as a bearer when the stream requires one. The secret keys every hash
    # in an event, so a table holder without it cannot test a guessed email against the table.
    call_events_url: str = ""
    call_events_token: str = Field(default="", repr=False)
    call_events_hmac_secret: str = Field(default="", repr=False)
    # Comma-separated team ids whose calls are evaluation traffic (`is_eval` on their events).
    call_events_eval_orgs: str = ""
    # The code identity stamped on every analytics event as `build`. Empty means "use the commit the
    # host exposes, else the installed package version" (analytics.build_id), so an operator only
    # sets TREG_BUILD when the platform does not publish a commit variable.
    build: str = ""
    # Intercom Messenger (support chat; treg's own workspace). Empty app_id = OFF, so self-hosted
    # instances never load the widget. The app_id is public (visible in page source); the secret
    # signs user_hash for identity verification and must never reach the browser.
    intercom_app_id: str = ""
    intercom_secret: str = ""
    # Where the client address comes from (client_ip.py). A header only the edge can set wins
    # (`cf-connecting-ip` behind Cloudflare); else the entry this many hops from the RIGHT of
    # X-Forwarded-For, the one the nearest trusted proxy appended (0 = clients connect directly,
    # use the socket peer). The first X-Forwarded-For entry is client-written and never trusted.
    client_ip_header: str = ""
    trusted_proxy_hops: int = Field(default=1, ge=0, le=5)
    # A header only the edge can set that carries the client's autonomous system number (digits).
    # Empty = unknown. Read only to pass it on with a forwarded sponsored call.
    client_asn_header: str = ""
    # Comma-separated addresses or CIDR blocks that skip every per-IP rate window (an authorized
    # security test, a monitoring probe); per-email, per-user and deployment-wide windows still apply.
    rate_limit_exempt_ips: str = ""
    # Comma-separated `treg.extensions` entry-point names that must be installed (policy.py), so a
    # deployment that relies on a private policy extension refuses to start without it. Empty =
    # load whatever is installed, which for a plain install is nothing.
    required_extensions: str = ""
    # The secret the main service sends with each request it forwards to the sponsored service
    # (`bootstrap_sponsored`). That service refuses to start without it.
    sponsored_forward_token: str = Field(default="", repr=False)
    # The sponsored service's base URL. The main service forwards `/call/<id>:free` there; empty =
    # this deployment offers no sponsored calls.
    sponsored_forward_url: str = ""

    @model_validator(mode="after")
    def _sponsored_forward_configuration(self):
        if self.sponsored_forward_url:
            try:
                url = urlsplit(self.sponsored_forward_url)
                valid = url.scheme in {"http", "https"} and bool(url.hostname) and not url.query
            except ValueError:
                valid = False
            if not valid:
                raise ValueError("TREG_SPONSORED_FORWARD_URL must be an http(s) base URL")
            if not self.sponsored_forward_token:
                raise ValueError("TREG_SPONSORED_FORWARD_URL needs TREG_SPONSORED_FORWARD_TOKEN")
        return self
    # Cloudflare Turnstile on the email sign-in form. Both keys empty = OFF, so self-hosted
    # instances load no widget and call no Cloudflare. The site key is public (sent to the
    # browser through /captcha.js); the secret only ever reaches siteverify. `observe` records each
    # outcome and changes nothing; `enforce` refuses a code to a missing or invalid token and
    # withholds signup credit from a new account when Cloudflare could not answer.
    turnstile_site_key: str = ""
    turnstile_secret: str = ""
    # Comma-separated frontend hostnames a token must have been solved on. Empty = the host of
    # public_url. List every host the dashboard is served from (aliases included), never localhost
    # in production.
    turnstile_hostnames: str = ""
    turnstile_mode: Literal["observe", "enforce"] = "observe"
    # Off: a new GitHub/Google address signs in at once with signup credit, as with no widget; the
    # email door keeps its check.
    turnstile_social: bool = True
    # Registry OAuth apps for the non-Google providers (oauth_providers.py). Empty = that provider
    # is listed as unconfigured rather than failing part-way through a consent.
    # treg's own Google Ads developer token, from OUR approved manager account. Ads needs it on
    # every call ALONGSIDE the user's OAuth — it identifies the calling application, not the user,
    # and grants no access to our ad accounts. Holding it centrally is the whole point: a user
    # would otherwise wait weeks for Google to approve one of their own.
    google_ads_developer_token: str = ""
    # Google Ads consents through a DEDICATED OAuth client in its own Cloud project — NOT the shared
    # google_client_id. A developer token is permanently welded to the first Cloud project it calls
    # from, and the shared project is already paired to a different token, so Ads must use a client
    # from the project its live token is paired with. Empty = Ads shows as unconfigured (correct — it
    # can't work without this) rather than silently reusing the wrong client.
    google_ads_client_id: str = ""
    google_ads_client_secret: str = ""
    # Google Ads conversion upload. This customer id and the refresh token below are both required;
    # if either is empty the whole feature is OFF (tests stay inert and self-hosters send nothing) —
    # the same gate shape analytics.py uses for posthog_key.
    google_ads_customer_id: str = ""
    # Manager (MCC) account used to access google_ads_customer_id. Optional for direct client auth;
    # when present this is sent as login-customer-id. It cannot be inferred from Secret.resource_ref,
    # which is the TARGET client account selected in discovery, not its manager.
    google_ads_login_customer_id: str = ""
    # treg's OWN long-lived refresh token for the Data Manager conversion uploader — a PLATFORM
    # credential, obtained once, out of band, by an operator via the OAuth playground with scope
    # https://www.googleapis.com/auth/datamanager. It is exchanged against `google_ads_client_id`/
    # `_secret` above (the refresh token is issued against that client, so it must be redeemed with
    # it), never against a customer's own OAuth connection: the uploader ships treg's OWN marketing
    # conversions to treg's OWN ad account, a different purpose from a customer connecting Ads to
    # read their campaign data, and the two must not share a credential or a consent screen. Empty
    # = the whole feature is OFF. See docs/context/architecture/ads-conversions.md.
    ads_conv_refresh_token: str = ""
    # Enhanced Conversions for Leads. OFF: the outbox only ever holds click-attributed teams and the
    # upload carries click ids alone. ON: every human-owned team's signup,
    # first call and first payment is queued, and each upload event also carries the SHA-256 of the
    # team creator's normalised email as a `userData` identifier, so Google can match a conversion
    # to a signed-in viewer who watched or clicked an ad on ANOTHER device (a YouTube pre-roll on a
    # phone, the signup on a laptop) — the journey a click id can never connect. Turn on only after
    # the Ads account has accepted the Customer Data Terms and enabled Enhanced conversions for
    # leads; until then Google rejects the identifiers and the rows would dead-letter.
    ads_conv_user_data: bool = False

    # Dub Partners, the affiliate program (docs/context/architecture/affiliates.md). The workspace API
    # key: a `dub_test_` key from the staging workspace in test environments, a `dub_` key in
    # production. Empty = the whole feature is OFF: no click cookie, no lead upload, no Stripe
    # metadata, and the friend referral behaves as before.
    dub_api_key: str = Field(default="", repr=False)
    # The lead event name Dub records at team creation. Dub deduplicates leads on
    # (customerExternalId, eventName), so changing it after launch re-opens every team to a lead.
    dub_lead_event: str = "Sign up"
    # The program's referral-link domain on Dub (the short-link host partners share). A partner code
    # given with `treg login --ref`/`treg org create --ref` is the key of a link on this domain. Empty
    # = code-only leads wait in the outbox, retrying, until it is set.
    dub_link_domain: str = ""
    # Dub requires a country on a lead created without a click. The request's `CF-IPCountry` is used
    # when present; this is the fallback. It shapes Dub's partner analytics only, never money.
    dub_default_country: str = "US"
    # The most bonus credit one paid top-up can earn from a partner offer set in Dub, whatever the
    # offer says. A typo in Dub ($500 for $5, 200% for 20%) is then a bounded mistake, not a free
    # balance. The offer's minimum top-up is the friend referral's (`referral_min_topup_micro`).
    affiliate_bonus_max_micro: int = 50_000_000  # $50

    linkedin_client_id: str = ""
    linkedin_client_secret: str = ""

    x_client_id: str = ""
    x_client_secret: str = ""
    # TikTok issues a separate app (and separate key/secret) per sandbox, so a dev deployment
    # points at a sandbox client while production points at the reviewed one.
    tiktok_client_id: str = ""
    tiktok_client_secret: str = ""
    # Facebook Login credentials. These continue to back Facebook Pages, Meta Ads, and the optional
    # Page-based Instagram authorization method.
    meta_client_id: str = ""
    meta_client_secret: str = ""
    # Business Login for Instagram has its own Instagram App ID and App Secret. Meta documents
    # these under Instagram → API setup with Instagram login. They are not interchangeable with
    # the Facebook Login app credentials above.
    instagram_client_id: str = ""
    instagram_client_secret: str = ""
    # A Postiz OAuth app (pca_ client id, pcs_ secret), created under Developers on
    # platform.postiz.com with the redirect URL {public_url}/oauth/callback. The Developers link is
    # on the plan page too, so the app can be made before choosing a plan.
    postiz_client_id: str = ""
    postiz_client_secret: str = ""
    # Comma-separated registry review keys that do not yet have production access. Remove one key
    # when its review is approved; set an explicit empty value when all reviews are complete.
    oauth_review_pending: str = "instagram-login,page-messages,page-engagement"
    # Comma-separated provider service ids this deployment has paused (TREG_PAUSED_PROVIDERS), e.g.
    # one whose upstream access this deployment's app has lost. A paused provider leaves catalog
    # search and the connect listing, and its calls and connects are refused with a typed 503
    # `provider_paused` before any hold or upstream request. Existing connections are kept as they
    # are and work again once the id is removed. Empty (the default) pauses nothing.
    paused_providers: str = ""
    # Optional JSON object {service: message} (TREG_PAUSED_PROVIDER_MESSAGES) replacing the default
    # paused message for a service. Malformed JSON fails at boot rather than showing nothing.
    paused_provider_messages: str = ""
    # Advertising OAuth platforms — unset by default, so these providers list as "not configured"
    # until this deployment registers its own developer app on each network.
    microsoft_ads_client_id: str = ""
    microsoft_ads_client_secret: str = ""
    snapchat_ads_client_id: str = ""
    snapchat_ads_client_secret: str = ""
    tiktok_ads_client_id: str = ""
    tiktok_ads_client_secret: str = ""
    pinterest_client_id: str = ""
    pinterest_client_secret: str = ""

    # Overridable for tests; real Google by default.
    google_authorize_url: str = "https://accounts.google.com/o/oauth2/v2/auth"
    google_token_url: str = "https://oauth2.googleapis.com/token"
    google_userinfo_url: str = "https://openidconnect.googleapis.com/v1/userinfo"

    # Email one-time-code login (the third identity door). Dev mode RETURNS the code in the API
    # response, which is an unauthenticated account-takeover vector in prod — so it defaults OFF and
    # must be explicitly enabled (TREG_EMAIL_DEV_MODE=true) for local testing without a mail sender.
    email_dev_mode: bool = False
    frontend_dev: bool = False  # Local SQLite development only; use Vite module scripts.

    # The WHOLE email-domain blocklist (TREG_BLOCKED_EMAIL_DOMAINS), comma-separated:
    # "example-one.io,example-two.net". There is no list in the code; empty (the default) blocks
    # nothing. A listed domain blocks itself AND every subdomain, case-insensitively, at every
    # sign-up and sign-in door and at the door that creates a promo-funded team (POST /orgs).
    # Configuration rather than code because bulk registration moves to a new domain in
    # minutes, and a defence that needs a deploy to keep up is always behind. Existing accounts on a
    # listed domain are suspended out of band, so listing one strands nobody legitimate. A blocklist,
    # deliberately: no allowlist, no table, no admin UI.
    blocked_email_domains: str = ""

    # Sign-in codes for designated accounts that cannot receive email, such as the demo account an
    # app directory's reviewers use: `email=<sha256 hex of the code>,...`. For a listed email the
    # email-code door sends nothing and accepts only the configured code, under the same attempt and
    # start limits as an emailed one. Only the hash is configured; use a long random code. Empty
    # (the default) leaves every email on the normal emailed code.
    fixed_login_codes: str = ""

    @field_validator("fixed_login_codes")
    @classmethod
    def _fixed_login_codes_shape(cls, v: str) -> str:
        for part in (p for p in v.split(",") if p.strip()):
            email, sep, digest = part.partition("=")
            if not sep or "@" not in email or not re.fullmatch(r"[0-9a-fA-F]{64}", digest.strip()):
                raise ValueError("fixed_login_codes entries must be email=<64-hex sha256>")
        return v

    @field_validator("paused_provider_messages")
    @classmethod
    def _paused_provider_messages_shape(cls, v: str) -> str:
        if v.strip():
            try:
                parsed = json.loads(v)
            except ValueError:
                raise ValueError("paused_provider_messages must be a JSON object") from None
            if not isinstance(parsed, dict) or not all(
                    isinstance(k, str) and isinstance(m, str) and m.strip() for k, m in parsed.items()):
                raise ValueError("paused_provider_messages must map service ids to non-empty strings")
        return v

    @field_validator("platform_partners")
    @classmethod
    def _platform_partners_shape(cls, v: str) -> str:
        _parse_platform_partners(v)
        return v

    @field_validator("platform_accounts")
    @classmethod
    def _platform_accounts_shape(cls, v: str) -> str:
        _parse_platform_pools(v)  # raises ValueError on a malformed value
        return v

    @field_validator("route_provider_sample_pct")
    @classmethod
    def _route_provider_sample_pct_shape(cls, v: str) -> str:
        if not v.strip():
            return v
        try:
            parsed = json.loads(v)
        except ValueError:
            raise ValueError("route_provider_sample_pct must be a JSON object") from None
        if not isinstance(parsed, dict) or not all(
            isinstance(provider, str) and re.fullmatch(r"[a-z0-9][a-z0-9-]*", provider)
            and isinstance(pct, int) and not isinstance(pct, bool) and 0 <= pct <= 100
            for provider, pct in parsed.items()
        ):
            raise ValueError("route_provider_sample_pct must map lowercase providers to integer percentages from 0 to 100")
        return v

    @field_validator("ranking_tiers")
    @classmethod
    def _ranking_tiers_shape(cls, v: str) -> str:
        _parse_ranking_tiers(v)
        return v

    @property
    def ranking_tier_map(self) -> dict[str, dict[str, str]]:
        return _parse_ranking_tiers(self.ranking_tiers)

    @property
    def route_provider_sample_percentages(self) -> dict[str, int]:
        return json.loads(self.route_provider_sample_pct) if self.route_provider_sample_pct.strip() else {}

    @property
    def fixed_login_code_hashes(self) -> dict[str, str]:
        """The normalised `TREG_FIXED_LOGIN_CODES` entries; empty = no designated accounts."""
        return _fixed_login_codes(self.fixed_login_codes)

    @property
    def blocked_email_domain_set(self) -> frozenset[str]:
        """The normalised `TREG_BLOCKED_EMAIL_DOMAINS` entries; empty = nothing is blocked."""
        return _blocked_email_domains(self.blocked_email_domains)

    # Frictionless local mode: `curl … | sh` brings up a server you are already signed into, with no
    # account, email or password. Only takes effect when `single_user_ok` allows it (see below).
    single_user: bool = False
    # Where the bootstrapped token is written so the CLI/installer can pick it up (0600).
    single_user_token_file: str = "~/.treg/local-token"

    @property
    def single_user_ok(self) -> bool:
        """No-login mode: ONE person on ONE machine, so the dashboard opens already signed in.

        Guarded exactly like `expose_dev_code`, because a no-login dashboard reachable from the
        internet would hand the whole registry to anyone who found it. Both must hold:
          - a LOCAL sqlite database (a Postgres URL means a real deploy), and
          - a loopback `public_url` (so it is not fronted by a public domain).
        A stray TREG_SINGLE_USER=true in production therefore does nothing.
        """
        return self.single_user and self.local_dev

    @property
    def local_dev(self) -> bool:
        """A registry on this machine, never a deploy: a LOCAL sqlite database behind a loopback
        `public_url`. The one test for both; `single_user_ok` and the dev tab marker rest on it."""
        host = (urlsplit(self.public_url).hostname or "").lower()
        return "sqlite" in self.database_url and host in ("localhost", "127.0.0.1", "0.0.0.0", "::1", "")

    @property
    def platform_provider_set(self) -> frozenset[str]:
        """The allow-listed tier-4 providers (comma-separated `TREG_PLATFORM_PROVIDERS`)."""
        return frozenset(p.strip().lower() for p in self.platform_providers.split(",") if p.strip())

    @property
    def table_team_set(self) -> frozenset[str]:
        return frozenset(p.strip().lower() for p in self.table_teams.split(",") if p.strip())

    @property
    def table_user_set(self) -> frozenset[str]:
        return frozenset(p.strip().lower() for p in self.table_users.split(",") if p.strip())

    @property
    def hub_user_set(self) -> frozenset[str]:
        """`hub_users` parsed: lower-cased emails, empty means no restriction by person."""
        return frozenset(p.strip().lower() for p in self.hub_users.split(",") if p.strip())

    @property
    def hub_limited(self) -> bool:
        """The hub is on only for some readers: a team list or a person list is set."""
        return bool(self.hub_team_set or self.hub_user_set)

    @property
    def hub_team_set(self) -> frozenset[str]:
        """`hub_teams` parsed: lower-cased slugs, empty means no restriction."""
        return frozenset(p.strip().lower() for p in self.hub_teams.split(",") if p.strip())

    def platform_provider_enabled(self, provider: str) -> bool:
        """Whether this deployment allows a catalog fallback for `provider`.

        Most fallbacks also need `platform_key_for`. A catalog endpoint explicitly verified as
        anonymous needs only this operator-controlled switch because no provider credential or
        provider balance is used.
        """
        return (provider or "").lower() in self.platform_provider_set

    def platform_slots(self, provider: str) -> tuple[PlatformSlot, ...]:
        """Every treg-owned account behind `provider`, the primary first; empty without a primary
        key. Says nothing about the allow-list: `platform_key_for` stays the serving switch."""
        setting = platform_setting_name(provider)
        primary = getattr(self, setting, "") or ""
        if not primary:
            return ()
        return (PlatformSlot(PRIMARY_SLOT, {}),
                *self.platform_extra_accounts().get((provider or "").lower(), ()))

    def platform_extra_accounts(self) -> dict[str, tuple[PlatformSlot, ...]]:
        """`TREG_PLATFORM_ACCOUNTS` by provider, whether or not the primary key is set."""
        return {provider: tuple(PlatformSlot(label, values) for label, values in sorted(accounts.items()))
                for provider, accounts in _parse_platform_pools(self.platform_accounts).items()}

    def platform_credential(self, setting: str, account: str | None) -> str:
        """The value a `platform_setting` binding injects. Without an account, the deployment's
        own field: the primary account. With one (`<provider>/<label>`), that account's value, or
        "" when it is not configured: another account's credential would act on objects that exist
        only on the named one."""
        if account is None:
            return getattr(self, setting, "") or ""
        provider, _, label = account.partition("/")
        values = _parse_platform_pools(self.platform_accounts).get(provider, {}).get(label, {})
        return values.get(setting, "")

    def platform_partner(self, provider: str, account: str | None) -> str:
        """The partner name `provider` knows an account by: the primary's without an account, the
        named account's own otherwise, and "" when that one holds none. The primary's name on
        another account would attribute its traffic to the wrong account."""
        if account is None:
            return _parse_platform_partners(self.platform_partners).get((provider or "").lower(), "")
        return self.platform_credential(PARTNER_SETTING, account)

    def platform_credential_values(self, setting: str) -> tuple[str, ...]:
        """Every value `setting` holds across treg's accounts: what error-body masking hides."""
        own = (getattr(self, setting, "") or "").strip()
        pooled = (values.get(setting, "")
                  for accounts in _parse_platform_pools(self.platform_accounts).values()
                  for values in accounts.values())
        return tuple(dict.fromkeys(v for v in (own, *pooled) if v))

    def platform_key_for(self, provider: str) -> str | None:
        """treg's own key for `provider`, or None if tier 4 must not serve it. BOTH conditions have to
        hold — the provider is allow-listed AND a key is configured — so neither half alone can start
        spending our money. Returns the value only; callers put the SETTING NAME in the binding
        (`platform_setting_name`) so the key itself never travels through a tool row."""
        if not self.platform_provider_enabled(provider):
            return None
        return getattr(self, platform_setting_name(provider), "") or None

    @property
    def platform_daily_cap_micro(self) -> int:
        return int(round(self.platform_daily_cap_usd * 1_000_000))

    @property
    def overflow_daily_budget_micro(self) -> int:
        return int(round(self.overflow_daily_budget_usd * 1_000_000))

    def overflow_key_for(self, aggregator: str) -> str | None:
        return getattr(self, f"overflow_key_{aggregator}", "") or None

    @property
    def oauth_billed_set(self) -> frozenset[str]:
        """OAuth providers whose registry-connect calls are metered (comma-separated
        `TREG_OAUTH_BILLED_PROVIDERS`). Empty = the current free behavior."""
        return frozenset(p.strip().lower() for p in self.oauth_billed_providers.split(",") if p.strip())

    @property
    def otp_retry_first_domains_set(self) -> frozenset[str]:
        return frozenset(d.strip().lower() for d in self.otp_retry_first_domains.split(",") if d.strip())

    @property
    def end_user_paused_set(self) -> frozenset[str]:
        return frozenset(p.strip().lower() for p in self.end_user_paused_providers.split(",") if p.strip())

    @property
    def end_user_default_list(self) -> list[str]:
        return sorted({p.strip().lower() for p in self.end_user_default_providers.split(",") if p.strip()})

    @property
    def oauth_review_pending_set(self) -> frozenset[str]:
        """Provider-registry review keys awaiting production access."""
        return frozenset(
            key.strip().lower() for key in self.oauth_review_pending.split(",") if key.strip()
        )

    @property
    def no_cache_providers_set(self) -> frozenset[str]:
        """Provider ids whose answers this deployment never stores."""
        return frozenset(
            key.strip().lower() for key in self.no_cache_providers.split(",") if key.strip()
        )

    @property
    def paused_providers_set(self) -> frozenset[str]:
        """Provider service ids this deployment has paused."""
        return frozenset(
            key.strip().lower() for key in self.paused_providers.split(",") if key.strip()
        )

    def paused_provider_message(self, service: str, display_name: str) -> str:
        """What a caller or a user is told about a paused provider."""
        if self.paused_provider_messages.strip():
            custom = json.loads(self.paused_provider_messages).get(service)
            if custom:
                return custom.strip()
        return (f"{display_name} is temporarily paused on treg. Your existing connection is saved "
                "and starts to work again when it is resumed. No action is needed from you.")

    @property
    def expose_dev_code(self) -> bool:
        """Dev login codes may be returned in the response ONLY on a local sqlite database — never on a
        real (Postgres) deploy. So even a stray TREG_EMAIL_DEV_MODE=true in production can't leak codes."""
        return self.email_dev_mode and "sqlite" in self.database_url

    # Transactional email via Resend (OTP sign-in codes + team invitations). Empty key = no real
    # send (dev mode still returns the code; prod without a key silently skips the send). From must
    # be a Resend-verified domain.
    resend_api_key: str = ""
    email_from: str = "treg <no-reply@treg.to>"
    # The From, on another domain, of a sign-in code asked for again while the last one is unused: a
    # block on `email_from`'s domain then cannot stop sign-in. Empty = `email_from` every time. The
    # key is read only with a From; empty = `resend_api_key`, which must be allowed that domain.
    otp_retry_from: str = ""
    otp_retry_resend_api_key: str = ""
    # Comma-separated recipient domains, matched exactly, whose first code also goes from
    # `otp_retry_from`. Empty = only a retry does.
    otp_retry_first_domains: str = ""
    # The owner email of `treg-worker billing autotopup-blocked` (application/autotopup_notice.py):
    # its own From, Reply-To and Resend key. An empty From sends no such email. Resend refuses a key
    # for a domain it is not allowed to send from, so a From outside treg.to needs its own key; the
    # shared `resend_api_key` is used only for a From on treg.to itself.
    autotopup_blocked_email_from: str = ""
    autotopup_blocked_email_reply_to: str = ""
    autotopup_blocked_resend_api_key: str = ""
    # Lifecycle email (application/lifecycle_email.py): its own From and Reply-To. An empty From
    # sends none. `updates_resend_api_key` is a Resend key allowed to send from the From's domain; the
    # shared `resend_api_key` is used only for a From on treg.to itself.
    lifecycle_email_from: str = ""
    lifecycle_email_reply_to: str = ""
    updates_resend_api_key: str = ""
    # `treg-worker lifecycle balance-refused` sends only while this is true as well; its dry run always counts.
    lifecycle_balance_refused_enabled: bool = False
    # `treg-worker lifecycle second-day` sends only while this is true as well. Percent of teams that get
    # it, and percent in the comparison group, which never does. Neither may change during a test.
    lifecycle_second_day_enabled: bool = False
    lifecycle_second_day_email_percent: int = 50
    lifecycle_second_day_comparison_percent: int = 50
    # The dashboard banner for the same teams as `balance-refused`, apart from the email.
    balance_refused_banner_enabled: bool = False


@lru_cache
def get_settings() -> Settings:
    return Settings()
