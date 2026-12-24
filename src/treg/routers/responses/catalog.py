"""The open `/catalog/*` reads: platform shelves, a provider's tools, search and one endpoint."""

from __future__ import annotations

from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, WithJsonSchema

# A JSON number kept as it was computed: an int stays an int and a float a float.
Number = Annotated[int | float, WithJsonSchema({"type": "number"})]


class CatalogCost(BaseModel):
    """A catalog row's price: its billing declaration as the provider file states it, plus what
    treg computes from it (`usd` for one chargeable event, and the display, range and trial
    members when they apply). The declaration's settlement members (`table`, `reserve`,
    `settle`, `usage`, `fallback`, the evidence fields and provider-specific blocks named after
    the provider) follow each provider's billing model, so they pass through unenumerated."""

    model_config = ConfigDict(extra="allow")

    type: str | None = None
    value: Number | None = None
    currency: str | None = None
    unit: str | None = None
    per: Number | None = None
    usd: Number | None = None
    usd_min: Number | None = None
    usd_default: Number | None = None
    varies: bool | None = None
    display_usd: Number | None = None
    display_unit: str | None = None
    display_prefix: str | None = None
    display_suffix: str | None = None
    rate_usd: Number | None = None
    rate_usd_min: Number | None = None
    rate_unit: str | None = None
    trial_calls_per_team_day: int | None = None


class ObservedSeed(BaseModel):
    ok_rate: Number
    runs: int


class Observed(BaseModel):
    """What served calls say about a tool over the last 30 days. Below the sample floor only the
    counts are published. A hub tool shown beside providers carries its seeded rate (`estimated`,
    `seed`); a hub row in search carries only `ok_rate` and `samples`."""

    samples: int
    decided: int | None = None
    ok_rate: Number | None = None
    p50_ms: Number | None = None
    p95_ms: Number | None = None
    last_ok_days: int | None = None
    hit_rate: Number | None = None
    hit_samples: int | None = None
    estimated: bool | None = None
    seed: ObservedSeed | None = None


class ReviewQuote(BaseModel):
    usefulness: str
    reason: str
    client: str | None
    month: str


class Reviews(BaseModel):
    """What agents said after using a tool's result: `teams` banded, the `share` of each verdict
    once enough teams reviewed it, and quotes cleared for publishing (left out of sibling rows)."""

    teams: int
    samples: list[ReviewQuote] | None = None
    share: dict[str, Number] | None = None


class WalletTerms(BaseModel):
    """Whether a caller with no treg account can pay for this tool with a wallet, while agent
    payments are on."""

    payable: bool
    note: str
    free_for_task_owner: bool | None = None
    reason: str | None = None
    protocols: list[str] | None = None
    minimum_payment_micro: int | None = None
    fee_bps: int | None = None


class DailyFreeOffer(BaseModel):
    """A sponsored call the caller may make with `:free`: today's calls `left` of the daily
    `limit` (both null unless the caller's team and its balance are known) and the sponsor, when
    one pays for every pool behind the row. On `catalog get` and platform pages, `call_template`
    is the `:free` call line while available."""

    left: int | None
    limit: int | None
    sponsored_by: str | None
    call_max_usd: Number | None = None
    unavailable_until: str | None = None
    call_template: str | None = None


class CompareLink(BaseModel):
    """On a provider's page: the job this tool does on its platform, where several providers do it."""

    capability: str
    key: str
    providers: int
    description: str


class ProviderCachePolicy(BaseModel):
    """The provider's licence judgment on keeping its answers (`archive.md`), with its source."""

    mode: str
    max_age_s: int | None = None
    license_quote: str | None = None
    source_url: str | None = None
    checked: str | None = None
    ignore_paths: list[str] | None = None


class ProviderInfo(BaseModel):
    """A provider's display name plus its curated facts: limits, pricing page, docs and cache
    policy, each only when the provider file states it. A public provider's own page adds its
    `auth_kind`, `summary`, `docs_url` and whether this server serves it."""

    service: str
    display_name: str
    limits: str | None = None
    pricing_url: str | None = None
    docs: str | None = None
    cache: str | ProviderCachePolicy | None = None
    auth_kind: str | None = None
    summary: str | None = None
    docs_url: str | None = None
    enabled: bool | None = None


class RouteDefault(BaseModel):
    """What a call with no route suffix runs, when published rules order its calls."""

    variant: str
    note: str


class RouteVariantOffer(BaseModel):
    """Another route variant offered beside a routed endpoint's default call. Search rows carry
    only `note`; `catalog get` adds `call_template`."""

    note: str
    call_template: str | None = None


class CatalogEndpointView(BaseModel):
    id: str
    provider: str
    provider_display: str
    name: str
    summary: str
    note: str | None = None
    method: str
    path: str
    scope: str
    tier: str
    kind: str
    authorization_method: str | None = None
    authorization_methods: list[str] | None = None
    authorization_paths: dict[str, Any] | None = None
    required_scopes: list[str] | None = None
    required_resource: str | None = None
    token_type: str | None = None
    domain: str
    call_template: str | None = None
    cost: CatalogCost | None
    async_: dict[str, Any] | None = Field(alias="async")
    platform_eligible: bool | None
    platform_auth: str | None = None
    platform_blocked: str | None
    miss: dict[str, Any] | None
    not_found: dict[str, Any] | None = None
    status: str | None
    status_note: str | None
    superseded_by: str | None
    verified: str | None
    added: str | None
    docs_url: str
    has_example: bool
    input: dict[str, Any] | None
    strict_query: bool | None = None
    strict_body: bool | None = None
    body_allowlist: bool | None = None
    test_request: dict[str, Any] | None
    routed_children: list[str] | None = None
    miss_billed_by: list[str] | None = None
    capability: str | None = None
    capability_description: str | None = None
    platform: str | None = None
    platform_label: str | None = None
    score: Number | None = None
    observed: Observed | None = None
    reviews: Reviews | None = None
    wallet: WalletTerms | None = None
    daily_free: DailyFreeOffer | None = None
    compare: str | CompareLink | None = None
    children_hidden: int | None = None
    overflow_price_usd: Number | None = None
    overflow_price_unit: str | None = None
    overflow_via: str | None = None
    your_values: dict[str, str] | None = None
    your_values_note: str | None = None
    route_default: RouteDefault | None = None
    route_variants: dict[str, RouteVariantOffer] | None = None


class HubCatalogRow(BaseModel):
    """An approved hub tool as a catalog row: a maker's tool made of tools, not a provider's."""

    id: str
    kind: str
    hub: bool
    version: int | None = None
    name: str
    summary: str
    provider: str
    provider_display: str
    capability: str | None
    capability_description: str | None = None
    platform: str | None = None
    tier: str | None = None
    verified: bool | None = None
    added: str | None = None
    method: str
    path: str
    writes: bool | None = None
    cost: CatalogCost
    price_line: str
    price_label: str | None = None
    price_range: str
    price_from_tests: bool
    price_samples: int
    price_low_micro: int | None
    price_high_micro: int | None
    made_of: int | None = None
    score: Number | None = None
    observed: Observed | None = None
    reviews: Reviews | None = None


class CatalogNoticeRow(BaseModel):
    """The row a search adds for a Python CLI too old to print the client-notice header, telling
    it to update."""

    id: str
    kind: Literal["notice"]
    provider: str
    capability: str
    cost: None
    summary: str


CatalogRow = CatalogEndpointView | HubCatalogRow | CatalogNoticeRow


class PlatformShelf(BaseModel):
    slug: str
    label: str
    category: str
    featured: int | None
    summary: str
    price_from: CatalogCost | None
    capabilities: int
    endpoints: int
    verified: int
    providers: list[str]


class CatalogPlatforms(BaseModel):
    platforms: list[PlatformShelf]
    providers: dict[str, str]
    generated_from: str


class PlatformRef(BaseModel):
    slug: str
    label: str
    category: str


class CapabilityGroup(BaseModel):
    id: str
    description: str
    endpoints: list[CatalogEndpointView]


class DomainRow(BaseModel):
    kind: str
    capability: str | None
    description: str
    title: str | None = None
    domain: str
    endpoints: list[CatalogEndpointView]
    compare: str | None = None


class DomainSection(BaseModel):
    domain: str
    rows: list[DomainRow]


class PlatformProvider(ProviderInfo):
    auth_kind: str | None
    enabled: bool
    metered: bool


class CatalogPlatform(BaseModel):
    platform: PlatformRef
    capabilities: list[CapabilityGroup]
    extended: list[CatalogEndpointView]
    hidden_count: int
    domains: list[DomainSection]
    providers: dict[str, PlatformProvider]


class ProviderShelf(BaseModel):
    slug: str
    label: str
    tools: list[CatalogEndpointView]


class CatalogProvider(BaseModel):
    provider: ProviderInfo
    platforms: list[ProviderShelf]


class SearchJob(BaseModel):
    """A job on the judged page: how many vendors do it, how many of its rows the page shows."""

    capability: str
    providers: int
    shown: int


class NearMiss(BaseModel):
    """A tool that matched some of the query's words, when nothing matched them all."""

    endpoint_id: str
    matches: list[str]
    missing: list[str]


class CatalogSearch(BaseModel):
    query: str
    count: int
    total: int
    results: list[CatalogRow]
    hints: list[str] | None = None
    led_by: list[str] | None = None
    near: list[NearMiss] | None = None
    engine: str | None = None
    verdict: str | None = None
    reason: str | None = None
    jobs: list[SearchJob] | None = None
    sort: str | None = None
    added_within_days: int | None = None
    capped_at_days: int | None = None
    daily_free_only: bool | None = None
    daily_free_unsupported: str | None = None


class RelatedCapability(BaseModel):
    endpoint_id: str
    capability: str
    does: str


class QuoteCost(BaseModel):
    """A price as one line of a routed quote reads it: the price and its unit, not how it settles."""

    type: str | None = None
    value: Number | None = None
    currency: str | None = None
    per: Number | None = None
    unit: str | None = None
    usd: Number | None = None
    usd_min: Number | None = None
    varies: bool | None = None
    display_usd: Number | None = None
    display_unit: str | None = None
    display_prefix: str | None = None
    display_suffix: str | None = None
    rate_usd: Number | None = None
    rate_usd_min: Number | None = None
    rate_unit: str | None = None
    trial_calls_per_team_day: int | None = None


class RoutedPlanRow(BaseModel):
    """One ranked child. Rates and latency appear only when measured; `skipped` says why the
    router would not call it on treg's key."""

    endpoint_id: str
    accepts: list[list[str]]
    usd: Number | None
    cost: QuoteCost | None
    hit_rate: Number | None = None
    usd_per_hit: Number | None = None
    works: Number | None = None
    p50_ms: Number | None = None
    exhausted: bool | None = None
    skipped: str | None = None


class RoutedAlsoRow(BaseModel):
    """The same job from a provider the router does not choose, still callable by id."""

    endpoint_id: str
    usd: Number | None
    cost: QuoteCost | None


class ContractOutputItems(BaseModel):
    type: str | list[str]


class ContractOutputField(BaseModel):
    type: str
    required: bool | None = None
    note: str | None = None
    format: str | None = None
    items: ContractOutputItems | None = None


class RoutedContract(BaseModel):
    """The answer every child is mapped to: the identity variants it takes, its core output, the
    miss rule, derived fields and, when declared, the fields a complete answer fills."""

    identity: list[list[str]]
    output: dict[str, ContractOutputField]
    miss: str
    derive: dict[str, str]
    complete: list[str] | None = None


class RoutedQuote(BaseModel):
    """How a routed endpoint would serve a call on treg's key: its contract, the ranked children,
    the same job from unverified providers, the default ceiling and the routing headers."""

    contract: RoutedContract | None
    plan: list[RoutedPlanRow]
    also: list[RoutedAlsoRow]
    max_cost_usd: Number
    headers: dict[str, str]


class CatalogSibling(BaseModel):
    """Another provider (or an approved hub tool) doing the same job."""

    id: str
    provider: str
    provider_display: str
    name: str
    kind: str
    cost: CatalogCost | None
    scope: str | None = None
    platform_eligible: bool | None = None
    status: str | None = None
    status_note: str | None = None
    superseded_by: str | None = None
    verified: str | None = None
    params: list[str] | None = None
    observed: Observed | None = None
    reviews: Reviews | None = None
    hub: bool | None = None
    summary: str | None = None
    capability: str | None = None
    method: str | None = None
    path: str | None = None
    price_line: str | None = None
    price_range: str | None = None
    price_from_tests: bool | None = None
    price_samples: int | None = None
    price_low_micro: int | None = None
    price_high_micro: int | None = None


class CatalogEndpointDetail(BaseModel):
    endpoint: CatalogEndpointView
    provider: ProviderInfo
    siblings: list[CatalogSibling]
    siblings_ranked: bool
    observed_pending: bool | None = None
    related_capabilities: list[RelatedCapability] | None = None
    routing: RoutedQuote | None = None
    call_template: str | None = None
    example_response: Any
    hints: list[str]


class HubCallTemplate(BaseModel):
    cli: str
    http: str
    body: dict[str, Any]
    headers: dict[str, str]


class HubCheckSummary(BaseModel):
    status: str | None
    checked_at: str | None


class HubToolContract(BaseModel):
    """A hub tool's public contract: what it takes, returns and costs. Never its script, the
    maker's own tools or a key."""

    id: str
    kind: str
    hub: bool
    version: int
    name: str
    summary: str
    provider: str
    provider_display: str
    method: str
    path: str
    added: str | None
    inputs: dict[str, Any]
    output: Any
    writes: bool
    recipe: str
    limits: dict[str, Any]
    cost: CatalogCost
    price_line: str
    pay_note: str
    price_range: str
    price_from_tests: bool
    price_samples: int
    price_low_micro: int | None
    price_high_micro: int | None
    made_of: int
    sends_inputs_to: list[str]
    status: str
    health: str
    fails_in_a_row: int
    check: HubCheckSummary
    call_template: HubCallTemplate
    page: str
    readme: str
    capability: str | None
    capability_description: str
    observed: Observed | None = None


class HubMaker(BaseModel):
    display_name: str
    kind: str


class HubEndpointDetail(BaseModel):
    endpoint: HubToolContract
    provider: HubMaker
    siblings: list[CatalogSibling]
    hints: list[str] | None = None


CatalogEndpointAnswer = CatalogEndpointDetail | HubEndpointDetail


class PricingProvider(BaseModel):
    name: str
    logo: bool


class PricingPlatform(BaseModel):
    label: str
    category: str
    logo: bool


class PricingEndpointPrice(BaseModel):
    kind: Literal["own_key", "trial", "from", "up_to", "range", "fixed", "estimated"]
    usd: Number | None
    unit: str | None = None
    calls_per_team_day: int | None = None
    min_usd: Number | None = None
    max_usd: Number | None = None


class PricingEndpoint(BaseModel):
    id: str
    name: str
    provider: str
    routed: bool
    price: PricingEndpointPrice


class PricingGroup(BaseModel):
    capability: str | None
    name: str
    platform: str
    route_id: str | None
    endpoints: list[PricingEndpoint]


class CatalogPricing(BaseModel):
    currency: Literal["USD"]
    providers: dict[str, PricingProvider]
    platforms: dict[str, PricingPlatform]
    groups: list[PricingGroup]
