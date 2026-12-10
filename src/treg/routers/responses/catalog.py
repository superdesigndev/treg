"""The open `/catalog/*` reads: platform shelves, a provider's tools, search and one endpoint."""

from __future__ import annotations

from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, WithJsonSchema

# A JSON number kept as it was computed: an int stays an int and a float a float.
Number = Annotated[int | float, WithJsonSchema({"type": "number"})]


class CatalogCost(BaseModel):
    """A catalog row's price block with the computed `usd` for one chargeable event. The block's
    other members follow the provider's billing model, so they are not enumerated."""

    model_config = ConfigDict(extra="allow")

    type: str | None = None
    value: Number | None = None
    currency: str | None = None
    unit: str | None = None
    per: Number | None = None
    usd: Number | None = None


class ProviderInfo(BaseModel):
    """A provider's display name plus its curated facts (limits, pricing page, docs), which vary by
    provider."""

    model_config = ConfigDict(extra="allow")

    service: str
    display_name: str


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
    call_template: str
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
    capability: str | None = None
    capability_description: str | None = None
    platform: str | None = None
    platform_label: str | None = None
    score: Number | None = None
    observed: dict[str, Any] | None = None
    reviews: dict[str, Any] | None = None
    wallet: dict[str, Any] | None = None
    compare: str | dict[str, Any] | None = None
    children_hidden: int | None = None
    overflow_price_usd: Number | None = None
    overflow_price_unit: str | None = None
    overflow_via: str | None = None
    your_values: dict[str, Any] | None = None
    your_values_note: str | None = None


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
    observed: dict[str, Any] | None = None
    reviews: dict[str, Any] | None = None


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
    capability: str
    providers: Any
    shown: Any


class CatalogSearch(BaseModel):
    query: str
    count: int
    total: int
    results: list[CatalogRow]
    hints: list[str] | None = None
    led_by: list[str] | None = None
    near: list[dict[str, Any]] | None = None
    engine: str | None = None
    verdict: str | None = None
    reason: str | None = None
    jobs: list[SearchJob] | None = None
    sort: str | None = None
    added_within_days: int | None = None
    capped_at_days: int | None = None


class RelatedCapability(BaseModel):
    endpoint_id: str
    capability: str
    does: str


class RoutedQuote(BaseModel):
    """How a routed endpoint would serve a call on treg's key: its contract, the ranked children,
    the same job from unverified providers, the default ceiling and the routing headers."""

    contract: dict[str, Any] | None
    plan: list[dict[str, Any]]
    also: list[dict[str, Any]]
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
    observed: dict[str, Any] | None = None
    reviews: dict[str, Any] | None = None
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
    call_template: str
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
    observed: dict[str, Any] | None = None


class HubMaker(BaseModel):
    display_name: str
    kind: str


class HubEndpointDetail(BaseModel):
    endpoint: HubToolContract
    provider: HubMaker
    siblings: list[CatalogSibling]
    hints: list[str] | None = None


CatalogEndpointAnswer = CatalogEndpointDetail | HubEndpointDetail
