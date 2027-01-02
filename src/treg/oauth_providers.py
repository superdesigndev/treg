"""Curated OAuth provider registry — the providers treg itself holds an approved app for.

The generic connect flow (`POST /oauth/start`) takes a caller-supplied client_id/secret/URIs —
BYO mode, for any OAuth2 provider. This registry is the OTHER half: providers where **treg** owns
the registered app, so a user picks a provider and consents, supplying nothing.

That asymmetry is the point of a hosted registry. The gating cost on these platforms is not the
OAuth dance, it's the approval behind it — a Google Ads developer token, Meta App Review, the
LinkedIn Marketing Developer Platform. A user cannot self-serve those at any effort level; we
have already cleared them. BYO stays available for anyone who holds better access than we do.

**Scopes are per CAPABILITY, never per provider.** Someone connecting Search Console must never be
shown "See, edit, create, and delete your Google Ads accounts and data" — that consent screen loses
the user, and it asks for authority the capability doesn't need.
"""

from __future__ import annotations

import hashlib
import hmac
import json
from dataclasses import dataclass, replace
from urllib.parse import urlsplit

from .config import PRIMARY_SLOT, platform_setting_name, get_settings
from .domain.connections import authorization as connection_authorization


# Compatibility name for callers that still import provider definitions from this legacy module.
OAuthAuthorizationMethod = connection_authorization.AuthorizationMethod


@dataclass(frozen=True)
class CatalogTarget:
    """An additional approved upstream root for this provider's catalog endpoints.

    Catalog YAML may select one by exact hostname, but cannot introduce a new credential target.
    Empty auth fields inherit the provider's normal injection profile.
    """

    host: str
    base_url: str
    token_location: str = ""
    token_header: str = ""
    token_param: str = ""
    token_format: str = ""


@dataclass(frozen=True)
class OAuthProvider:
    """One provider treg holds an app for.

    `client_id_setting` / `client_secret_setting` name attributes on Settings rather than raw env
    vars, so the credentials load from `.env` the same way every other treg setting does.
    """

    service: str  # stable id used in URLs and by the CLI
    display_name: str
    auth_uri: str
    token_uri: str

    scopes: dict[str, list[str]]  # capability -> the scopes that capability actually needs
    client_id_setting: str
    client_secret_setting: str
    # Which shelf this sits on in the marketplace. A flat list of eleven providers reads as a pile;
    # grouped, someone connecting a social account never scans past four analytics tools. It lives
    # here rather than in the dashboard so a new provider can't be left silently ungrouped — the
    # default lands it in "Other", which is visible enough to get noticed and fixed.
    # CATEGORY_ORDER below decides the order the shelves appear in.
    category: str = "Other"
    # One line for the marketplace card: what an agent can actually DO with this connected, in
    # plain terms. Not a tagline — someone scanning a grid of twenty is deciding whether this is
    # the thing that answers their question.
    summary: str = ""
    # "oauth"  — treg holds an approved app; the user consents and supplies nothing.
    # "token"  — the user brings their OWN bot/app token. Correct where a workspace-scoped bot
    #            is the natural unit (Slack): our app can't be installed into their workspace on
    #            their behalf, and a shared app would put treg between them and their own data.
    #            Setup is a form, not a redirect, so the provider carries the instructions.
    # "public" — a keyless public API: nothing to connect or verify. Its catalog rows are served
    #            only as `platform_auth: anonymous`; the provider is left out of the Connect listing.
    auth_kind: str = "oauth"
    token_label: str = ""  # "Bot token"
    token_placeholder: str = ""  # "xoxb-…"
    token_header: str = "Authorization"
    token_format: str = "Bearer {secret}"
    # Where the pasted credential rides. "header" (default) injects it as token_header; "query"
    # injects it as the token_param query parameter — Semrush authenticates the classic API with
    # `?key=…`, not a header. Drives both the connect-time probe and the provisioned tool's binding.
    token_location: str = "header"  # "header" | "query" | "json"
    token_param: str = ""  # query/JSON field name outside the default header shape
    # Provider protocol headers that are required on EVERY request but are not credentials. The
    # provisioner turns these into ordinary constant-format bindings, so the generic proxy still
    # only applies bindings and never learns provider-specific behavior. A tuple keeps this frozen
    # dataclass immutable and makes accidental process-wide mutation impossible.
    required_headers: tuple[tuple[str, str], ...] = ()
    # Shown on the provider page and in the capability modal, i.e. everywhere Connect can be
    # clicked, BEFORE the consent popup opens. For providers whose consent screen names something
    # the user has not seen on treg: the Meta app is registered as "Crewlet", a sibling product, so
    # without this the popup asks them to authorize a stranger. Meta Developer Policy 1.6 wants the
    # relationship disclosed at the point of consent, not in a docs link.
    consent_notice: str = ""
    setup_url: str = ""  # one-click app creation, pre-filled where the platform supports it
    setup_action_label: str = ""
    setup_steps: tuple[str, ...] = ()
    setup_note: str = ""
    # Where a token provider reports the scopes it was actually granted. There is no consent
    # response to read them from, so without this a connection claims "0 scopes" while holding a
    # perfectly well-scoped token.
    token_scopes_header: str = ""
    base_url: str = ""  # upstream API root, so a successful connect can auto-provision the tool
    # Earlier base_urls. A team tool registered on one still wins a catalog call (tier 1) and
    # relays to its own base_url; only treg's routing moved.
    legacy_base_urls: tuple[str, ...] = ()
    # A provider's catalog can span additional API roots. These roots are executable policy, not
    # catalog data: a YAML `host` only selects an exact entry from this allow-list, so a catalog
    # edit cannot redirect an injected team or platform credential to an arbitrary host.
    catalog_targets: tuple[CatalogTarget, ...] = ()
    # Copy-paste sample calls stamped onto the provisioned tool's `examples`, surfaced by
    # `tool ls`. The single most useful thing to carry here is the API VERSION: Google's REST APIs
    # version the URL path (v25/...) and a wrong guess returns an HTML 404, not a hint — agents
    # otherwise burn calls guessing. `{resource}` is a placeholder the agent substitutes.
    examples: tuple[dict, ...] = ()
    docs_url: str = ""
    # A cheap authenticated GET on base_url that proves the credential still works, mirroring the
    # env-import catalog's `probe`; without one, health can never say more than "nothing has called
    # this yet". It must live on base_url, NOT discover_base_url: the probe runs against the
    # provisioned tool's own host.
    probe_path: str = ""
    # An ABSOLUTE URL to verify a pasted key against, used only at connect time when the cheapest
    # key-check lives on a DIFFERENT host than base_url — Semrush's free unit-balance endpoint is on
    # www.semrush.com, not the api.semrush.com data host. When empty the connect probe is
    # base_url + probe_path. This does not become the tool's ongoing health probe (that is probe_path).
    probe_url: str = ""
    # A JSON field in the probe response that must be TRUTHY for the key to be valid — for providers
    # that answer HTTP 200 even on a BAD key and signal validity only in the body (Slack: "ok";
    # Apollo: "is_logged_in"). Empty means trust the HTTP status (most providers 401/400 a bad key).
    token_verify_field: str = ""
    # The INVERSE: reject if this JSON field is present/truthy — for providers that answer 200 with an
    # error object on a bad key (Serpstat's JSON-RPC `error`).
    token_reject_field: str = ""
    # POST-style verify probe, for providers whose key-check needs a request body (Serpstat's JSON-RPC
    # limits call). `probe_method` defaults to GET; `probe_json` is sent as the JSON body when set.
    probe_method: str = "GET"
    probe_json: dict | None = None
    # Provider-wallet cost of one successful pasted-key verification. Zero is the normal case.
    # A positive value makes the probe connect-only: it is disclosed from typed data in the UI and
    # is never persisted as a Tool health check, so `health --run` cannot quietly spend BYOK funds.
    probe_cost_micro: int = 0
    # Encode the pasted secret before storing: "base64" turns a pasted `login:password` into the Base64
    # blob HTTP Basic needs (DataForSEO, Moz), so `token_format="Basic {secret}"` renders correctly and
    # the stored value injects the same way on every proxy call.
    token_encode: str = ""
    # Accept only when a JSON field EQUALS a value — for providers that answer 200 with a status
    # string (Majestic: {"Code":"OK"} on success vs {"Code":"FailedRequestViaAPI"} on a bad key).
    token_ok_field: str = ""
    token_ok_value: str = ""
    # Status codes that mean INVALID KEY specifically (default: any >=400 rejects). Coresignal has no
    # free probe, so we POST an empty body: a valid key answers 400/422 (bad request, no charge) while
    # an invalid key answers 401 — so only 401/403 should count as a bad-key rejection there.
    probe_reject_statuses: tuple[int, ...] = ()
    # Some APIs authenticate with a credential pair in the request body. The first connect step
    # cannot prove the primary half until the user supplies the second; these statuses mean
    # "store it as unchecked and continue the pair setup", never "verified".
    probe_deferred_statuses: tuple[int, ...] = ()
    # On treg's key, each team is served by its own sub-account that treg opens at the provider
    # under treg's main account (docs/context/architecture/team-accounts.md). The relay injects that
    # team's key, never the main key, except on a row that names `platform_account: primary`.
    team_accounts: bool = False

    # Per-provider auth quirks. Defaults match Google, which is the common case.
    auth_params: dict[str, str] | None = None  # extra ?query on the consent URL
    pkce: bool = False  # S256 challenge/verifier (X requires it)
    # TikTok treats a localhost redirect as a desktop app and then requires PKCE, with the
    # challenge as hex SHA-256 rather than base64url. A web redirect (treg.to) sends none.
    pkce_loopback_hex: bool = False
    token_endpoint_auth_method: str = "client_secret_post"  # or client_secret_basic (X)
    # OAuth2 says the client identifier is `client_id` and scopes are space-delimited. TikTok obeys
    # neither: it reads `client_key` and splits scopes on commas. Both are snapshotted onto the
    # PendingOAuth so the callback and every later refresh speak the same dialect as the consent URL.
    client_id_param: str = "client_id"  # TikTok: "client_key"
    scope_separator: str = " "  # TikTok: ","
    consent_only_scopes: tuple[str, ...] = ()
    unreported_scopes: tuple[str, ...] = ()
    # Meta hands back a ~1-2 HOUR user token from the authorization-code exchange and never issues
    # a refresh_token. Left alone, every Meta connection would be dead before the user finished
    # reading the success page. A second call — grant_type=fb_exchange_token — swaps it for a
    # ~60-day token, which is the longest Meta will give a user credential. That still can't be
    # renewed unattended, so the connection surfaces through the same `needs_reconnect` path as
    # LinkedIn's non-refreshable tokens rather than pretending it auto-heals.
    long_lived_exchange: bool = False
    # Instagram Login uses a different long-lived exchange and a renewable 60-day access token.
    # Empty keeps the standard provider behavior; "instagram" snapshots that protocol on PendingOAuth.
    long_lived_exchange_style: str = ""
    # Meta apps with "Require App Secret" refuse every server call whose token is not paired with
    # `appsecret_proof` = HMAC-SHA256(app secret, token). Declared on the profiles that ride treg's
    # Meta app; `appsecret_proof()` below decides when one is owed.
    appsecret_proof: bool = False
    # The shape of the access tokens this platform writes into its own answers. A call on an end
    # user's connection never returns one (`evidence.hide_issued_tokens`).
    issued_token: str = ""
    # One logical catalog provider can expose explicit, separate grants. Each method selects a
    # protocol profile without changing the provider id or duplicating its endpoint catalog.
    authorization_methods: tuple[OAuthAuthorizationMethod, ...] = ()
    default_capability_name: str = ""
    # Optional rollout default for a plain Connect. Keep `default_capability` as the provider's
    # broadest semantic tier; this can point new users at a reviewed subset while wider access is
    # still in provider review.
    connect_default_capability_name: str = ""
    # Method used while the semantic default method is still behind a registry review key.
    review_fallback_authorization_method: str = ""
    # Scopes the provider refuses for accounts without a role on treg's app until its app review
    # is approved, keyed by the review key in `TREG_OAUTH_REVIEW_PENDING`; a grant still lists
    # them. `review_refusal` is the JSON path of the provider's error code and the codes it uses
    # for that refusal; `app_reviewer` is the company that runs the review.
    review_scopes: tuple[tuple[str, tuple[str, ...]], ...] = ()
    review_refusal: tuple[str, tuple[int, ...]] = ("", ())
    app_reviewer: str = ""
    # Method assigned to grants created before explicit method identity existed. Empty means the
    # provider's normal default. This keeps compatibility policy in provider metadata.
    legacy_authorization_method: str = ""

    # Some providers need a SECOND credential alongside the user's OAuth token — Google Ads wants a
    # developer-token header from an approved MCC. We can't auto-provision a working tool from the
    # OAuth alone, so we say what's missing and let the user supply it; once they do, the tool is
    # built with BOTH bindings and the connection becomes callable.
    extra_credential_note: str = ""
    extra_credential_label: str = ""  # what to call it in the UI, e.g. "Developer token"
    extra_credential_header: str = ""  # the header it's injected as, e.g. "developer-token"
    extra_credential_location: str = "header"  # "header" | "query" | "json" | "path"
    # query/JSON name, or the `{placeholder}` a path credential fills; header remains the default
    extra_credential_param: str = ""
    # Settings attribute holding TREG's own value for it. When set, users supply nothing and the
    # tool is provisioned with a platform binding; the per-user prompt is only the fallback.
    extra_credential_setting: str = ""
    # TIER 4 ONLY: settings attribute holding treg's own second credential for platform-served
    # calls, when the extra credential is PER-USER (extra_credential_setting stays empty so a
    # user's connect never rides treg's half of the pair — Tomba rejects a mismatched key/secret).
    # `platform_bindings` appends it as a second binding; user connections are untouched.
    platform_extra_setting: str = ""

    # Some providers bill the OWNER OF THE APP per use, whoever's token made the call - X bills
    # prepaid pay-per-use (per resource read, per post written; no plans). For those,
    # a registry connect rides treg's app and every call spends treg's credits, so the proxy meters
    # it against the org's balance (the same reserve→settle path as tier 4) when the deployment
    # allow-lists the provider (`TREG_OAUTH_BILLED_PROVIDERS` — see config.oauth_billed_set).
    # The rates are the provider-level DEFAULTS, used when the called route has no priced catalog
    # entry; a curated endpoint's own `cost` (catalog/x.yaml) wins when the path matches one.
    platform_billed: bool = False
    billed_read_usd: float = 0.0        # per resource returned, GET routes
    billed_write_usd: float = 0.0       # per request, write routes
    billed_write_link_usd: float = 0.0  # per request when the posted text carries a URL (X: 13x)

    @property
    def needs_extra_credential(self) -> bool:
        return bool(self.extra_credential_header or self.extra_credential_param)

    @property
    def extra_credential_name(self) -> str:
        return self.extra_credential_param or self.extra_credential_header

    @property
    def credential_path_params(self) -> frozenset[str]:
        """Catalog path placeholders the credential fills, never the caller."""
        if self.needs_extra_credential and self.extra_credential_location == "path":
            return frozenset({self.extra_credential_name})
        return frozenset()

    @property
    def platform_extra_credential(self) -> str:
        """treg's own value for the second credential, if this deployment has one."""
        if not self.extra_credential_setting:
            return ""
        return getattr(get_settings(), self.extra_credential_setting, "") or ""

    @property
    def extra_credential_is_platform(self) -> bool:
        return bool(self.platform_extra_credential)

    # Resource discovery: after consent, which sites/properties/accounts can this credential act on?
    # `resource_label` is what the thing is CALLED to a human — "site", "property", "account".
    # Never show the user the word "resource"; it means nothing outside this file.
    resource_label: str = "resource"
    resource_label_plural: str = ""  # defaults to label + "s"; set it when that's wrong ("properties")
    # Listing often lives on a different host than the data API (GA4 reports come from
    # analyticsdata, but its properties are listed by analyticsadmin), so discovery can override
    # the base URL. `discover_nested_key` expands a list nested inside each row.
    discover_base_url: str = ""  # defaults to base_url
    discover_path: str = ""
    discover_key: str = ""
    discover_nested_key: str = ""
    discover_id_field: str = "id"
    discover_label_field: str = ""
    # Listings return one page at a time. `discover_paging` names how to ask for the next one:
    # "google" follows `nextPageToken` as `pageToken`; "graph" follows Meta's `paging.next`, also
    # inside nested edges of the extra listing. A non-zero size asks for that many rows per page
    # (`pageSize` or `limit`); leave it 0 for an API without a size parameter.
    discover_paging: str = ""
    discover_page_size: int = 0
    # Some providers expose delegated assets through an agency or portfolio endpoint instead of
    # the primary account listing. `discover_extra_path` is a second listing fetched with the same
    # credential. Each row can hold primary-shaped resources at the dotted paths declared in
    # `discover_extra_list_paths`. The picker merges and deduplicates both sources. A failed extra
    # listing is ignored because an older grant can lack its scope while the primary result is valid.
    discover_extra_path: str = ""
    discover_extra_list_paths: tuple[str, ...] = ()
    # An empty successful listing is still non-working for providers whose grant must target one
    # discovered account. The detail is safe user-facing setup guidance.
    discovery_required: bool = False
    empty_resource_detail: str = ""

    # Most OAuth providers call their API with the token returned by the token endpoint. A provider
    # can instead declare a private lookup that derives a resource-scoped call credential after the
    # user selects an asset. The result stays in the encrypted OAuth blob, and the generic binding
    # injects `call_token_field`; neither the picker nor the caller sees the derived credential.
    call_token_field: str = "access_token"
    resource_token_path: str = ""
    resource_token_id_field: str = "id"
    resource_token_value_field: str = "access_token"
    # Extra values that a derived credential needs at call or setup time. Each pair is
    # (encrypted-blob key, dotted path in the matched discovery row). The connection workflow
    # interprets these as opaque provider data; provider names and asset types stay in this registry.
    resource_token_context_fields: tuple[tuple[str, str], ...] = ()
    resource_token_extra_path: str = ""
    resource_token_extra_list_paths: tuple[str, ...] = ()
    # A provider can require one remote setup call after resource selection. The path and payload
    # can use {resource_id} plus any names declared in resource_token_context_fields. This keeps the
    # shared workflow independent of one provider's asset model and setup protocol.
    resource_setup_method: str = ""
    resource_setup_path: str = ""
    resource_setup_scope: str = ""
    resource_setup_payload_location: str = "query"  # query | form | json
    resource_setup_payload: tuple[tuple[str, str], ...] = ()
    resource_setup_token_header: str = "Authorization"
    resource_setup_token_format: str = "Bearer {token}"
    resource_setup_success_field: str = "success"  # blank means any 2xx response is success
    resource_setup_success_value: object = True

    # Some vendors split ONE product across hosts: GA4 runs reports on analyticsdata but lists the
    # properties those reports need on analyticsadmin. The credential already covers both — Google
    # scopes are per-capability, not per-host — but /call/ resolution is per-HOST, so without a
    # second Tool row the agent is trapped: the admin path 404s on the data host (Google) and the
    # admin host 404s in treg ("no registered tool"). Each entry provisions one extra Tool
    # bound to the SAME secret: {"suffix", "base_url", optional "probe_path", optional "examples"}.
    # The suffix names it `<connection>-<suffix>` so a second account's tools stay distinct too.
    extra_tools: tuple = ()

    # Rendered into the DATA tool's examples the moment the user picks their site/property/account
    # (`POST /connections/{id}/resource`). `{resource}` = the picked id (resource_ref) and
    # `{resource_name}` = its human label. This closes the discovery loop from the other side:
    # the agent reads the ready-made call off the tool instead of hunting the admin API for ids.
    resource_example: dict | None = None

    # Some listings return only ids — Google Ads' listAccessibleCustomers gives
    # ["customers/1234567890", …] and nothing else. "1234567890" tells a user nothing about which
    # account they're choosing, so a provider can declare a per-row lookup for the human name.
    # `{id}` is the bare id (the last path segment of the resource id).
    enrich_path: str = ""  # POSTed to discovery_base + this
    enrich_body: dict | None = None
    enrich_label_path: str = ""  # dotted path into the response, e.g. "results.0.customer.name"
    enrich_header_name: str = ""  # optional per-row header, e.g. login-customer-id
    enrich_header_value: str = "{id}"

    @property
    def supports_enrichment(self) -> bool:
        return bool(self.enrich_path and self.enrich_label_path)

    # Some providers have nothing to CHOOSE between — a LinkedIn connection always acts as the one
    # member who consented. But which member that is still matters, so a provider can declare a
    # one-shot identity lookup run at connect time. It also captures the id the API needs (the
    # member URN), sparing the agent a round-trip it would otherwise make on every post.
    identity_path: str = ""
    identity_id_path: str = ""  # dotted path to the id, e.g. "sub"
    identity_label_path: str = ""  # dotted path to the display name, e.g. "name"
    identity_ref_format: str = "{id}"  # e.g. "urn:li:person:{id}"
    # A successful token exchange is not a usable connection when this lookup returns no account.
    identity_required: bool = False
    identity_is_handle: bool = False
    # Keep a required-identity failure beside the identity protocol. The shared callback must not
    # need provider names to explain why a completed consent did not yield a callable account.
    identity_missing_detail: str = ""

    @property
    def is_token_kind(self) -> bool:
        return self.auth_kind == "token"

    @property
    def uses_pasted_secret(self) -> bool:
        """A provider the user connects by PASTING a credential — a bring-your-own bot token
        (Slack, `auth_kind="token"`) or a plain API key (`auth_kind="key"`). Both share one connect
        path: verify the credential against a probe, store it as an env secret, auto-provision the
        tool. They differ only in the marketplace copy and, for a key, the header/query it rides in.
        `is_token_kind` stays narrower — it gates the Slack-only bot-setup wording."""
        return self.auth_kind in ("token", "key")

    @property
    def has_identity(self) -> bool:
        return bool(self.identity_path and self.identity_id_path)

    @property
    def match_account(self) -> bool:
        return self.auth_kind == "oauth" and self.has_identity and not self.supports_discovery

    @property
    def capabilities(self) -> list[str]:
        return sorted(self.scopes)

    @property
    def default_capability(self) -> str:
        """The capability a plain Connect asks for: the BROADEST one.

        Least-privilege-by-default sounds right but played badly. An agent product is asked to DO
        things, so most users need write eventually, and making them connect twice — once for read,
        once to widen it — is a worse experience than one honest consent screen. Users who want
        read-only can still pick it at connect time; capabilities are cumulative, so the broadest
        one contains the narrower ones."""
        # A token provider has no consent screen to size, so no capabilities — don't max() an
        # empty sequence and take the whole /oauth/providers listing down with it.
        if not self.scopes:
            return ""
        if self.default_capability_name:
            return self.default_capability_name
        return max(self.capabilities, key=lambda c: len(self.scopes[c]))

    @property
    def connect_default_capability(self) -> str:
        if self.connect_default_capability_name:
            return self.connect_default_capability_name
        default = self.default_capability
        pending = get_settings().oauth_review_pending_set
        method = self.authorization_for_capability(default)
        if not method or not method.review_key or method.review_key not in pending:
            return default
        fallback = next(
            (item for item in self.authorization_methods
             if item.name == self.review_fallback_authorization_method),
            None,
        )
        return (
            connection_authorization.method_connect_capability(self, fallback, pending)
            if fallback else default
        )

    def authorization_for_capability(self, capability: str) -> OAuthAuthorizationMethod | None:
        return connection_authorization.method_for_capability(self, capability)

    def profile_for_authorization(self, method: str) -> "OAuthProvider":
        return connection_authorization.provider_profile(self, method)

    def profile_for_catalog_host(self, host: str) -> "OAuthProvider":
        """Select an explicitly approved catalog target and its credential injection profile."""
        wanted = str(host or "").strip().lower()
        matches = [target for target in self.catalog_targets if target.host == wanted]
        if len(matches) != 1:
            raise ValueError(f"catalog host {wanted!r} is not uniquely approved for {self.service}")
        target = matches[0]
        parsed = urlsplit(target.base_url)
        if (parsed.scheme != "https" or parsed.netloc != wanted or parsed.hostname != wanted
                or parsed.username or parsed.password or parsed.query or parsed.fragment):
            raise ValueError(f"catalog target for {wanted!r} is not a safe HTTPS base URL")
        overrides = {"base_url": target.base_url}
        for field in ("token_location", "token_header", "token_param", "token_format"):
            if value := getattr(target, field):
                overrides[field] = value
        return replace(self, **overrides)

    def tool_lookup_urls(self, url: str) -> list[str]:
        """`url`, then the same path on each legacy base: where a team's own tool may be registered."""
        base = self.base_url.rstrip("/")
        if not url.startswith(base + "/"):
            return [url]
        return [url] + [old.rstrip("/") + url[len(base):] for old in self.legacy_base_urls]

    def authorization_method_name(self, stored: str) -> str:
        return connection_authorization.method_name(self, stored)

    @property
    def resource_plural(self) -> str:
        return self.resource_label_plural or f"{self.resource_label}s"

    @property
    def discovery_base(self) -> str:
        return self.discover_base_url or self.base_url

    @property
    def supports_discovery(self) -> bool:
        return bool(self.discover_path and self.discovery_base)

    @property
    def can_autoprovision(self) -> bool:
        """A tool we can build that will actually work with just this credential."""
        return bool(self.base_url) and (
            not self.needs_extra_credential or self.extra_credential_is_platform
        )

    def satisfied_capabilities(self, granted: list[str]) -> list[str]:
        """Which capabilities an existing grant already covers.

        Providers do not backfill scopes onto an issued grant, so adding a capability later means
        re-consenting. Comparing what was granted against what each capability needs is how we know
        to prompt for that instead of letting the call fail with an opaque 403."""
        have = set(granted).union(self.unreported_scopes)
        return [cap for cap, needed in sorted(self.scopes.items()) if set(needed) <= have]

    def scopes_for(self, capability: str) -> list[str]:
        try:
            return self.scopes[capability]
        except KeyError:
            raise ValueError(
                f"{self.service} has no capability {capability!r} "
                f"(known: {', '.join(self.capabilities)})"
            ) from None


# One shared Google OAuth client covers Search Console, Analytics, Business Profile, Tag Manager
# and YouTube — but each is registered separately so a connect only ever requests its own
# capability's scopes. Google Ads is the exception: its developer token is welded to a dedicated
# Cloud project, so GOOGLE_ADS below names the separate google_ads_client_id pair.

GOOGLE_SEARCH_CONSOLE = OAuthProvider(
    service="google-search-console",
    display_name="Google Search Console",
    auth_uri="https://accounts.google.com/o/oauth2/v2/auth",
    token_uri="https://oauth2.googleapis.com/token",
    scopes={
        # webmasters.readonly is NON-SENSITIVE: no Google verification, no OAuth user cap, and no
        # "unverified app" screen. Keep read the default so the common path stays gate-free.
        "read": ["https://www.googleapis.com/auth/webmasters.readonly"],
        # write INCLUDES read: a capability is a superset, never a swap. Requesting only the
        # broader scope would leave a connection that can write but reports "no read".
        "write": [
            "https://www.googleapis.com/auth/webmasters.readonly",
            "https://www.googleapis.com/auth/webmasters",
        ],
    },
    client_id_setting="google_client_id",
    client_secret_setting="google_client_secret",
    category="SEO",
    summary=(
        "Which queries and pages bring you organic traffic, what's indexed, and how rankings move over time."
    ),
    base_url="https://searchconsole.googleapis.com",
    docs_url="https://developers.google.com/webmaster-tools/v1/api_reference_index",
    examples=(
        {"method": "POST", "path": "webmasters/v3/sites/{site_url}/searchAnalytics/query",
         "note": "Search analytics. {site_url} is sc-domain:example.com or https://example.com/. "
                 "Pass {site_url} percent-encoded exactly once (sc-domain%3Aexample.com); never "
                 "re-encode a value read from the sites list. "
                 "Body: {\"startDate\":\"2026-06-01\",\"endDate\":\"2026-06-28\","
                 "\"dimensions\":[\"query\"]}. For a site TOTAL, omit dimensions — summing a "
                 "dimension does NOT equal the total."},
        {"method": "POST", "path": "v1/urlInspection/index:inspect",
         "note": "Index status — note the v1/ prefix, not webmasters/v3/. "
                 "Body: {\"inspectionUrl\":\"https://example.com/page\",\"siteUrl\":\"sc-domain:example.com\"}"},
    ),
    # GSC returns {"siteEntry": [{"siteUrl": "...", "permissionLevel": "..."}]}
    resource_label="site",
    probe_path="/webmasters/v3/sites",
    discover_path="/webmasters/v3/sites",
    discover_key="siteEntry",
    discover_id_field="siteUrl",
    discover_label_field="siteUrl",
)

GOOGLE_ANALYTICS = OAuthProvider(
    service="google-analytics",
    display_name="Google Analytics",
    auth_uri="https://accounts.google.com/o/oauth2/v2/auth",
    token_uri="https://oauth2.googleapis.com/token",
    scopes={"read": ["https://www.googleapis.com/auth/analytics.readonly"]},
    client_id_setting="google_client_id",
    client_secret_setting="google_client_secret",
    category="SEO",
    summary=(
        "Sessions, users, conversions and traffic sources — run any GA4 report your agent can describe."
    ),
    base_url="https://analyticsdata.googleapis.com",
    docs_url="https://developers.google.com/analytics/devguides/reporting/data/v1",
    examples=(
        {"method": "POST", "path": "v1beta/properties/{property_id}:runReport",
         "note": "Data API v1beta. Body: {\"dateRanges\":[{\"startDate\":\"28daysAgo\","
                 "\"endDate\":\"yesterday\"}],\"dimensions\":[{\"name\":\"pagePath\"}],"
                 "\"metrics\":[{\"name\":\"screenPageViews\"}]}. Use 'yesterday', not 'today' "
                 "(today is a partial day). Don't know your property id? The companion "
                 "`google-analytics-admin` tool lists them: GET v1beta/accountSummaries."},
    ),
    # No probe_path: the Data API is POST-only (runReport), and a probe must be a cheap GET on
    # base_url. Don't "fix" this by pointing at analyticsadmin — the probe runs against the
    # provisioned tool's own host, so it would test a host the tool never calls.
    # GA4 reports come from analyticsdata, but the property LIST lives on analyticsadmin, and the
    # properties are nested one level down inside each account summary.
    resource_label="property",
    resource_label_plural="properties",
    catalog_targets=(
        CatalogTarget(host="analyticsadmin.googleapis.com", base_url="https://analyticsadmin.googleapis.com"),
    ),
    discover_base_url="https://analyticsadmin.googleapis.com",
    discover_path="/v1beta/accountSummaries",
    discover_key="accountSummaries",
    discover_paging="google",
    discover_page_size=200,  # the API maximum; the default is 50
    discover_nested_key="propertySummaries",
    discover_id_field="property",
    discover_label_field="displayName",
    # The Admin API as a CALLABLE tool, not just connect-time discovery. Agents need it mid-task
    # ("which property id do I report on?"), and analytics.readonly already authorizes its reads —
    # without this row they called admin paths on the data host (Google 404) or the admin host with
    # no tool registered (treg 404). Both doors shut; this opens the correct one.
    extra_tools=(
        {"suffix": "admin",
         "base_url": "https://analyticsadmin.googleapis.com",
         "probe_path": "/v1beta/accountSummaries",
         "examples": [
             {"method": "GET", "path": "v1beta/accountSummaries",
              "note": "Every account and GA4 property this credential can see — the property ids "
                      "that runReport (on the google-analytics tool) needs."},
         ]},
    ),
    resource_example={
        "method": "POST", "path": "v1beta/{resource}:runReport",
        "note": "Your property “{resource_name}”. Body: {\"dateRanges\":[{\"startDate\":"
                "\"28daysAgo\",\"endDate\":\"yesterday\"}],\"dimensions\":[{\"name\":\"pagePath\"}],"
                "\"metrics\":[{\"name\":\"screenPageViews\"}]}",
    },
)

GOOGLE_BUSINESS_PROFILE = OAuthProvider(
    service="google-business-profile",
    display_name="Google Business Profile",
    auth_uri="https://accounts.google.com/o/oauth2/v2/auth",
    token_uri="https://oauth2.googleapis.com/token",
    # business.manage is NON-SENSITIVE per Google's own console — no scope review. The gate here is
    # the separate Business Profile API access request, which starts every project at zero quota.
    scopes={"manage": ["https://www.googleapis.com/auth/business.manage"]},
    client_id_setting="google_client_id",
    client_secret_setting="google_client_secret",
    category="SEO",
    summary=(
        "Your listings, reviews and local posts. Read what customers are saying and reply as the business."
    ),
    base_url="https://mybusinessaccountmanagement.googleapis.com",
    catalog_targets=tuple(
        CatalogTarget(host=f"{api}.googleapis.com", base_url=f"https://{api}.googleapis.com")
        for api in ("businessprofileperformance", "mybusiness", "mybusinessbusinessinformation",
                    "mybusinessnotifications", "mybusinessplaceactions", "mybusinessqanda",
                    "mybusinessverifications")
    ),
    docs_url="https://developers.google.com/my-business",
    resource_label="account",
    # base_url is mybusinessaccountmanagement, so the probe and the listing share a path here.
    probe_path="/v1/accounts",
    discover_path="/v1/accounts",
    discover_key="accounts",
    discover_paging="google",
    discover_page_size=20,  # the API default and maximum
    discover_id_field="name",
    discover_label_field="accountName",
)

_GTM_READ = [
    "https://www.googleapis.com/auth/tagmanager.readonly",
]
_GTM_WRITE = [
    *_GTM_READ,
    "https://www.googleapis.com/auth/tagmanager.edit.containers",
]

GOOGLE_TAG_MANAGER = OAuthProvider(
    service="google-tag-manager",
    display_name="Google Tag Manager",
    auth_uri="https://accounts.google.com/o/oauth2/v2/auth",
    token_uri="https://oauth2.googleapis.com/token",
    # Three honest tiers mirror GTM's release workflow. `write` can prepare changes in a workspace
    # but cannot turn them into a live release; `manage` adds version creation and publishing.
    # Deliberately absent: delete.containers, manage.users and manage.accounts. An agent that can
    # configure and publish tags does not also need authority to erase the whole container, change
    # who can access it, or administer the account.
    scopes={
        "read": _GTM_READ,
        "write": _GTM_WRITE,
        "manage": [
            *_GTM_WRITE,
            "https://www.googleapis.com/auth/tagmanager.edit.containerversions",
            "https://www.googleapis.com/auth/tagmanager.publish",
        ],
    },
    client_id_setting="google_client_id",
    client_secret_setting="google_client_secret",
    category="Advertising",
    summary=(
        "Audit tags, triggers and variables, prepare changes in a workspace, and publish a reviewed container version."
    ),
    base_url="https://tagmanager.googleapis.com",
    docs_url="https://developers.google.com/tag-platform/tag-manager/api/v2",
    examples=(
        {"method": "GET", "path": "tagmanager/v2/accounts",
         "note": "Every GTM account this Google user can access. Choose an account, then list its containers."},
    ),
    resource_label="account",
    probe_path="/tagmanager/v2/accounts",
    discover_path="/tagmanager/v2/accounts",
    discover_key="account",
    discover_paging="google",  # accounts.list takes pageToken but no pageSize
    discover_id_field="path",
    discover_label_field="name",
    resource_example={
        "method": "GET", "path": "tagmanager/v2/{resource}/containers",
        "note": "List the GTM containers in your selected account “{resource_name}”. Choose a container "
                "before listing its workspaces, tags, triggers or variables.",
    },
)

GOOGLE_ADS = OAuthProvider(
    service="google-ads",
    display_name="Google Ads",
    auth_uri="https://accounts.google.com/o/oauth2/v2/auth",
    token_uri="https://oauth2.googleapis.com/token",
    scopes={"manage": ["https://www.googleapis.com/auth/adwords"]},
    # Ads gets its OWN OAuth client, in a DIFFERENT Cloud project from the other Google providers.
    # A Google Ads developer token is permanently paired to the first Cloud project it calls from,
    # and the shared Google project is already welded to a different (stale) token — so Ads must
    # consent through a client in the same Cloud project the live developer token is paired with,
    # or the API rejects it with DEVELOPER_TOKEN_PROHIBITED. This is the only provider that doesn't
    # share google_client_id.
    client_id_setting="google_ads_client_id",
    client_secret_setting="google_ads_client_secret",
    category="Advertising",
    summary=(
        "Campaign spend, performance and keyword data across your accounts — and change campaigns when you're ready."
    ),
    base_url="https://googleads.googleapis.com",
    docs_url="https://developers.google.com/google-ads/api/docs/start",
    examples=(
        {"method": "POST", "path": "v25/customers/{customer_id}/googleAds:search",
         "note": "GAQL read. API version v25 (released 2026-07-22, sunsets ~Aug 2027). A version "
                 "that never existed 404s as HTML; a SUNSET one 400s with UNSUPPORTED_VERSION. "
                 "Body: {\"query\":\"SELECT campaign.name, metrics.cost_micros FROM campaign "
                 "WHERE segments.date DURING LAST_30_DAYS\"}"},
        {"method": "POST", "path": "v25/customers/{customer_id}/campaignBudgets:mutate",
         "note": "Mutate. Add \"validateOnly\":true first to dry-run. amountMicros: $1 = 1000000."},
    ),
    # Every Ads request carries TWO credentials: the user's OAuth bearer AND a `developer-token`
    # header from an approved manager (MCC) account, usually with `login-customer-id` as well.
    # Auto-provisioning a bearer-only tool would produce something that 401s on first use, so we
    # connect the credential and let the operator bind the developer token deliberately.
    extra_credential_note=(
        "Google Ads needs a developer token from your Google Ads manager (MCC) account as well as "
        "this sign-in. Add the token under Secrets, then bind it to the google-ads tool as a "
        "developer-token header."
    ),
    extra_credential_label="Developer token",
    extra_credential_header="developer-token",
    extra_credential_setting="google_ads_developer_token",
    # Which ad account should this connection act on? listAccessibleCustomers returns the accounts
    # the CONNECTED USER can reach — never ours.
    resource_label="account",
    probe_path="/v25/customers:listAccessibleCustomers",
    discover_path="/v25/customers:listAccessibleCustomers",
    discover_key="resourceNames",
    enrich_path="/v25/customers/{id}/googleAds:search",
    enrich_body={"query": "SELECT customer.descriptive_name FROM customer LIMIT 1"},
    enrich_label_path="results.0.customer.descriptiveName",
    enrich_header_name="login-customer-id",
)

# Every YouTube scope is SENSITIVE — there is no gate-free read the way webmasters.readonly is for
# Search Console, so this provider only works once the Google app clears verification. Uploads have
# a second, separate gate: until the project passes YouTube's compliance audit, videos.insert
# succeeds but the video is locked to private no matter what privacyStatus we send.
_YOUTUBE_READ = [
    "https://www.googleapis.com/auth/youtube.readonly",
]

YOUTUBE = OAuthProvider(
    service="youtube",
    display_name="YouTube",
    auth_uri="https://accounts.google.com/o/oauth2/v2/auth",
    token_uri="https://oauth2.googleapis.com/token",
    # Three capabilities because the gap between them is the whole story on YouTube: uploading a
    # video and being able to EDIT or DELETE one are different scopes. youtube.upload alone gets a
    # connection that can post and then never touch the post again, which is why `manage` exists.
    scopes={
        "read": _YOUTUBE_READ,
        "post": [*_YOUTUBE_READ, "https://www.googleapis.com/auth/youtube.upload"],
        "manage": [
            *_YOUTUBE_READ,
            "https://www.googleapis.com/auth/youtube.upload",
            "https://www.googleapis.com/auth/youtube",
            "https://www.googleapis.com/auth/youtube.force-ssl",
        ],
    },
    client_id_setting="google_client_id",
    client_secret_setting="google_client_secret",
    category="Social media",
    summary=(
        "Channel, video and playlist data with view counts and statistics. Upload and manage videos too."
    ),
    base_url="https://youtube.googleapis.com",
    docs_url="https://developers.google.com/youtube/v3/docs",
    # channels.list is 1 quota unit whatever `part` asks for, so take snippet: the Tools panel
    # prefills from this path, and a channel title reads better than an opaque UC… id. It 401s on a
    # dead token rather than returning an empty-but-successful list the way a bad filter would.
    probe_path="/youtube/v3/channels?part=snippet&mine=true",
    # Which channel does this connection post to? channels.list?mine=true answers for the connected
    # account. The title lives one level down in snippet, so the label is a dotted path.
    resource_label="channel",
    discover_path="/youtube/v3/channels?part=snippet&mine=true",
    discover_key="items",
    discover_id_field="id",
    discover_label_field="snippet.title",
)

LINKEDIN = OAuthProvider(
    service="linkedin",
    display_name="LinkedIn",
    auth_uri="https://www.linkedin.com/oauth/v2/authorization",
    token_uri="https://www.linkedin.com/oauth/v2/accessToken",
    # One capability: these scopes let the member read their own profile and post as themselves.
    # A read-only LinkedIn connection could do nothing but identify you, so offering the choice
    # would be a dialog with no real second option. Organization/page scopes need the Community
    # Management API on a company-verified app — a separate capability once that app is in use.
    scopes={"write": ["openid", "profile", "email", "w_member_social"]},
    client_id_setting="linkedin_client_id",
    client_secret_setting="linkedin_client_secret",
    category="Social media",
    summary=(
        "Post to your feed as yourself and read back how it performed."
    ),
    base_url="https://api.linkedin.com",
    docs_url="https://learn.microsoft.com/en-us/linkedin/consumer/integrations/self-serve/share-on-linkedin",
    auth_params={},  # LinkedIn rejects Google's access_type/prompt
    resource_label="member",
    # userinfo is the one LinkedIn path that needs no LinkedIn-Version header, so it survives their
    # quarterly version deprecations — a probe that rots is worse than no probe.
    probe_path="/v2/userinfo",
    identity_path="/v2/userinfo",
    identity_id_path="sub",
    identity_label_path="name",
    identity_ref_format="urn:li:person:{id}",
)

POSTIZ = OAuthProvider(
    service="postiz",
    display_name="Postiz",
    auth_uri="https://platform.postiz.com/oauth/authorize",
    token_uri="https://api.postiz.com/oauth/token",
    # One capability: a Postiz token acts on the whole workspace the user approves, and Postiz
    # grants the same two scopes to every app, so a narrower choice would not change the token.
    scopes={"write": ["mcp:read", "mcp:write"]},
    client_id_setting="postiz_client_id",
    client_secret_setting="postiz_client_secret",
    category="Social media",
    summary=(
        "Schedule posts to all your social channels and read how they performed."
    ),
    base_url="https://api.postiz.com/public/v1",
    docs_url="https://docs.postiz.com/public-api/introduction",
    resource_label="workspace",
    # /me names the workspace the token acts on, and with an OAuth token also the user who approved it.
    probe_path="/me",
    identity_path="/me",
    identity_id_path="organization.id",
    identity_label_path="organization.name",
)

MULTIGROUPPOSTER = OAuthProvider(
    service="multigroupposter",
    display_name="MultiGroupPoster",
    auth_uri="https://mcp.multiplegroupposter.com/authorize",
    token_uri="https://mcp.multiplegroupposter.com/token",
    # One capability: a MultiGroupPoster token acts on the person's whole MultiGroupPoster account,
    # and the server knows one scope, `mgp`. `offline_access` is the other scope it lists; a refresh
    # token is issued either way.
    scopes={"write": ["mgp", "offline_access"]},
    client_id_setting="multigroupposter_client_id",
    client_secret_setting="multigroupposter_client_secret",
    pkce=True,  # MultiGroupPoster refuses an authorize request without an S256 challenge
    auth_params={},  # it has no use for Google's access_type/prompt
    # MultiGroupPoster's API is its MCP server (Streamable HTTP, stateless, JSON answers). The MCP
    # SDK answers 406 unless Accept lists both types, so every call carries this header.
    required_headers=(("Accept", "application/json, text/event-stream"),),
    category="Social media",
    summary=(
        "Post to the Facebook groups you belong to, now or on a schedule, from your own Chrome "
        "and Facebook account."
    ),
    # Every catalog endpoint is a JSON-RPC POST to /v2, the MCP endpoint MultiGroupPoster's docs give.
    base_url="https://mcp.multiplegroupposter.com",
    docs_url="https://multiplegroupposter.com/ai-assistant/",
    resource_label="account",
    # No probe_path or identity_path: the server has no GET route for a token (GET /v2 answers 405).
)

SLACK = OAuthProvider(
    service="slack",
    display_name="Slack",
    # Bring-your-own-bot, not a treg-owned OAuth app. A Slack bot is workspace-scoped and belongs
    # to the workspace it's installed in — a shared treg app would sit between a team and their own
    # messages, and could never be installed on their behalf anyway. So the user creates a bot
    # (one click, pre-filled manifest) and pastes its token.
    auth_kind="token",
    token_label="Bot token",
    token_placeholder="xoxb-…",
    setup_url='https://api.slack.com/apps?new_app=1&manifest_json=%7B%22display_information%22%3A%20%7B%22name%22%3A%20%22treg%22%2C%20%22description%22%3A%20%22Let%20your%20AI%20agent%20read%20and%20post%20in%20Slack%2C%20with%20the%20token%20held%20server-side.%22%7D%2C%20%22features%22%3A%20%7B%22bot_user%22%3A%20%7B%22display_name%22%3A%20%22treg%22%7D%7D%2C%20%22oauth_config%22%3A%20%7B%22scopes%22%3A%20%7B%22bot%22%3A%20%5B%22chat%3Awrite%22%2C%20%22chat%3Awrite.public%22%2C%20%22channels%3Aread%22%2C%20%22groups%3Aread%22%2C%20%22im%3Aread%22%2C%20%22mpim%3Aread%22%2C%20%22channels%3Ahistory%22%2C%20%22groups%3Ahistory%22%2C%20%22users%3Aread%22%2C%20%22reactions%3Aread%22%2C%20%22reactions%3Awrite%22%2C%20%22files%3Aread%22%2C%20%22app_mentions%3Aread%22%5D%7D%7D%7D',
    setup_action_label="Create the Slack app (pre-filled)",
    setup_steps=(
        "Click the button above — it opens Slack with the bot and scopes already configured. "
        "Pick your workspace and hit Create.",
        "On the app page click \"Install to Workspace\" and allow it.",
        "Open OAuth & Permissions and copy the Bot User OAuth Token (xoxb-…) — "
        "NOT the App-Level Token (xapp-…).",
    ),
    setup_note="Public channels work immediately. For a private channel, /invite the bot first.",
    token_scopes_header="x-oauth-scopes",
    token_verify_field="ok",  # Slack answers 200 with {"ok": false} for a dead token
    auth_uri="", token_uri="",
    scopes={},  # scopes live in the manifest above; there is no consent screen to size
    client_id_setting="", client_secret_setting="",
    category="Community",
    summary=(
        "Read and post messages in your workspace with a bot you create and control."
    ),
    base_url="https://slack.com/api",
    docs_url="https://api.slack.com/web",
    probe_path="/auth.test",
    # No channel picker. `chat.postMessage` takes the channel per call, and the agent can list
    # channels itself through the proxy — so choosing one here duplicated a capability it already
    # has in order to store a preference nothing enforces. Providers where the resource is in the
    # request URL (a Search Console site, a GA property) keep theirs: there the human is making a
    # real choice the agent would otherwise have to guess on every call.
    # auth.test names the workspace and the bot, so a connection still says which Slack it is.
    identity_path="/auth.test",
    identity_id_path="team_id",
    identity_label_path="team",
)

X = OAuthProvider(
    service="x",
    display_name="X (Twitter)",
    auth_uri="https://x.com/i/oauth2/authorize",
    token_uri="https://api.x.com/2/oauth2/token",
    # X can omit media.write from the token response even when media uploads succeed.
    unreported_scopes=("media.write",),
    # offline.access is what makes the credential auto-refreshable; without it every connection
    # becomes a manual-reconnect chore in ~2 hours.
    default_capability_name="write",
    scopes={
        "read": ["tweet.read", "users.read", "offline.access"],
        "write": ["tweet.read", "tweet.write", "media.write", "bookmark.read", "bookmark.write",
                  "users.read", "offline.access"],
        "messages": ["tweet.read", "tweet.write", "media.write", "bookmark.read", "bookmark.write",
                     "users.read", "offline.access", "dm.read", "dm.write"],
    },
    client_id_setting="x_client_id",
    client_secret_setting="x_client_secret",
    category="Social media",
    summary=(
        "Read posts and timelines, publish as your account, and manage your bookmarks."
    ),
    base_url="https://api.x.com",
    docs_url="https://docs.x.com/x-api",
    pkce=True,  # X rejects an authorization code exchanged without a verifier
    token_endpoint_auth_method="client_secret_basic",  # and rejects the secret in the body
    auth_params={},
    resource_label="account",
    # Same path as the identity lookup and the Try-panel sample: cheap, authenticated, and it
    # returns the handle rather than an opaque id.
    probe_path="/2/users/me",
    identity_is_handle=True,
    identity_path="/2/users/me",
    identity_id_path="data.id",
    identity_label_path="data.username",
    # X bills treg's app per use (prepaid credits, no plans — docs.x.com/x-api/getting-started/
    # pricing). The card prices EVERY resource type separately, so these two
    # numbers are only a FALLBACK for a path no catalog entry claims (a route X ships that we have
    # not re-ingested): the post-read rate for a GET, the post-write rate for anything else. Both
    # catalog files now price every known route from the card itself — `catalog_ingest.X_RATES` —
    # so the fallback should be reached rarely, and when it is, it is a signal to re-ingest.
    # Note the exposure it carries: a fallback GET that turns out to have returned USERS was billed
    # at $0.005 and cost us $0.010. Raising it to the dearer rate would over-bill the far more
    # common post read, so the fix is coverage, not a bigger guess.
    # The $0.001 "owned read" rate is deliberately absent: X grants it only to an app's OWN owner,
    # which a registry connect's member never is.
    platform_billed=True,
    billed_read_usd=0.005,
    billed_write_usd=0.015,
    billed_write_link_usd=0.20,
)

# TikTok grants scopes through PRODUCTS, not à la carte: user.info.basic rides on Login Kit,
# video.upload on the Content Posting API, and video.publish only appears once that product's
# "Direct Post" toggle is on. So this scope set is really a statement about the portal config, and
# the two must be changed together — asking here for a scope the app doesn't carry fails at consent
# with scope_not_authorized rather than at build time.
# These four must stay in lockstep with the consent screen in the submitted demo video — TikTok
# rejects an app whose requested scopes exceed what the video shows, and each scope is a visible
# line on that screen. Adding one here means re-recording.
_TIKTOK_READ = ["user.info.basic", "user.info.profile", "video.list", "user.info.stats"]

TIKTOK = OAuthProvider(
    service="tiktok",
    display_name="TikTok",
    auth_uri="https://www.tiktok.com/v2/auth/authorize/",
    token_uri="https://open.tiktokapis.com/v2/oauth/token/",
    # draft and post are a real split, not a nicety: video.upload only puts the video in the
    # creator's inbox for them to finish by hand (and TikTok discards it after 24h), while
    # video.publish posts to the profile outright. A caller that wants review-before-publish
    # genuinely must not hold video.publish.
    scopes={
        "read": _TIKTOK_READ,
        "draft": [*_TIKTOK_READ, "video.upload"],
        "post": [*_TIKTOK_READ, "video.upload", "video.publish"],
    },
    client_id_setting="tiktok_client_id",
    client_secret_setting="tiktok_client_secret",
    category="Social media",
    summary=(
        "Your videos, follower and engagement stats, plus direct publishing."
    ),
    base_url="https://open.tiktokapis.com",
    docs_url="https://developers.tiktok.com/doc/login-kit-web/",
    client_id_param="client_key",  # not client_id — TikTok ignores the OAuth2 spelling
    scope_separator=",",  # not a space
    auth_params={},  # TikTok rejects Google's access_type/prompt
    pkce_loopback_hex=True,  # a local dev server's localhost callback is a desktop redirect to TikTok
    resource_label="account",
    # One connection = one authorized creator, so there is nothing to pick; identity_* labels it
    # instead of showing an empty picker. Cheap, authenticated, and returns a human name.
    probe_path="/v2/user/info/?fields=open_id,display_name",
    identity_path="/v2/user/info/?fields=open_id,display_name",
    identity_id_path="data.user.open_id",
    identity_label_path="data.user.display_name",
)

# Both Meta providers speak to the same host with the same app; they differ only in which asset the
# connection acts on (a Page vs an Instagram professional account) and therefore which scopes it
# needs. Kept as two providers rather than one with capabilities, because a user connecting
# Instagram must never see "manage your Facebook Pages' posts" on the consent screen.
_META_AUTH = "https://www.facebook.com/v25.0/dialog/oauth"
_META_TOKEN = "https://graph.facebook.com/v25.0/oauth/access_token"
_META_BASE = "https://graph.facebook.com/v25.0"
_INSTAGRAM_AUTH = "https://www.instagram.com/oauth/authorize"
_INSTAGRAM_TOKEN = "https://api.instagram.com/oauth/access_token"
_INSTAGRAM_BASE = "https://graph.instagram.com/v25.0"

# The Meta app behind all three providers is registered as "Crewlet" — a sibling product from the
# same company — and Facebook's consent screen renders only that bare app name, with no parent
# business. Someone who came here for treg would be asked to authorize a product they have never
# heard of. Say so before they click Connect, not after.
_META_CONSENT_NOTICE = (
    "You'll see Crewlet on Facebook: our Meta app by Superdesign Dev Inc, shared with treg."
)

# pages_show_list is the floor for BOTH providers: it is what returns the Page list, and an
# Instagram professional account is only reachable *through* the Page it is linked to.
# business_management sits next to it for the same reason it does on META_ADS: most agency-held
# Pages and Instagram accounts are OWNED by a Business portfolio, where the member has
# business-level access and no personal Page role — without this scope /me/businesses answers
# "Missing Permission" and those assets are undiscoverable, so the connect consents cleanly and
# then offers an empty picker.
_FB_READ = ["pages_show_list", "pages_read_engagement", "read_insights", "business_management"]

# One request walks the Business graph: each business row holds owned_pages and client_pages
# (the agency case), every entry shaped exactly like a /me/accounts row — so the same
# discover_id_field/label_field read both listings.
_META_BIZ_PAGE_LISTS = ("owned_pages.data", "client_pages.data")

# Graph API error codes 10 and 200 mean the app itself lacks the permission, whatever the token
# holds. https://developers.facebook.com/docs/graph-api/guides/error-handling
_META_PERMISSION_REFUSAL = ("error.code", (10, 200))

# https://developers.facebook.com/docs/facebook-login/guides/access-tokens
_META_ISSUED_TOKEN = r"(?:EAA|IGA|IGQ)[A-Za-z0-9_-]{30,}"

FACEBOOK = OAuthProvider(
    service="facebook",
    display_name="Facebook Pages",
    auth_uri=_META_AUTH,
    token_uri=_META_TOKEN,
    # read covers listing Pages, reading their content and their insights — Meta has no separate
    # analytics-only tier worth splitting out, and a Pages connection that cannot read insights is
    # not a useful read. post adds the one scope that actually publishes.
    scopes={
        "read": _FB_READ,
        "post": [*_FB_READ, "pages_manage_posts"],
        # The full account-operations tier: engagement moderation, visitor content, settings and
        # webhook subscriptions, Messenger, native Page video, lead retrieval — which Meta only
        # honors alongside pages_manage_ads, so the pair travels together — and the business's
        # product catalogs. One tier rather than several because these scopes are useless alone:
        # an agent moderating comments needs the visitor content it moderates, and an agent
        # working leads needs the form metadata around them.
        "manage": [
            *_FB_READ, "pages_manage_posts", "pages_manage_engagement",
            "pages_read_user_content", "pages_manage_metadata", "pages_messaging",
            "publish_video", "leads_retrieval", "pages_manage_ads", "catalog_management",
        ],
    },
    client_id_setting="meta_client_id",
    client_secret_setting="meta_client_secret",
    appsecret_proof=True,
    issued_token=_META_ISSUED_TOKEN,
    review_scopes=(
        ("page-engagement", ("pages_manage_engagement", "pages_read_user_content")),
        ("page-messages", ("pages_messaging",)),
    ),
    review_refusal=_META_PERMISSION_REFUSAL,
    app_reviewer="Meta",
    category="Social media",
    summary=(
        "Your Pages' posts, comments and reach — and publishing to them."
    ),
    base_url=_META_BASE,
    docs_url="https://developers.facebook.com/docs/pages-api",
    consent_notice=_META_CONSENT_NOTICE,
    auth_params={},  # Meta ignores Google's access_type/prompt; sending them just noises the URL
    long_lived_exchange=True,
    resource_label="Page",
    # A user can administer several Pages, so which one this connection acts on is a real choice.
    discover_path="/me/accounts?fields=id,name",
    discover_key="data",
    discover_paging="graph",
    discover_page_size=100,  # Graph's default page is 25
    discover_id_field="id",
    discover_label_field="name",
    discover_extra_path="/me/businesses?fields=owned_pages{id,name},client_pages{id,name}",
    discover_extra_list_paths=_META_BIZ_PAGE_LISTS,
    # Every Page edge rejects the user token (code 190 / subcode 2069032). Picking the Page derives
    # its Page token from the same listings, and calls inject that; the user token stays for the
    # picker. One connection therefore acts on one Page.
    call_token_field="page_access_token",
    resource_token_path="/me/accounts?fields=id,access_token",
    resource_token_extra_path="/me/businesses?fields=owned_pages{id,access_token},client_pages{id,access_token}",
    resource_token_extra_list_paths=_META_BIZ_PAGE_LISTS,
    # /me needs no extra scope. It returns the person before a Page is selected and the Page after,
    # so it answers for whichever token the tool injects.
    probe_path="/me?fields=id,name",
)

INSTAGRAM = OAuthProvider(
    service="instagram",
    display_name="Instagram",
    auth_uri=_INSTAGRAM_AUTH,
    token_uri=_INSTAGRAM_TOKEN,
    # Direct Instagram scopes are cumulative. `page-tools` is a separate grant, not a wider direct
    # grant: it starts Facebook Login and is stored beside the direct Instagram credential.
    scopes={
        "read": [
            "instagram_business_basic", "instagram_business_manage_insights",
        ],
        "post": [
            "instagram_business_basic", "instagram_business_manage_insights",
            "instagram_business_content_publish",
        ],
        "manage": [
            "instagram_business_basic", "instagram_business_manage_insights",
            "instagram_business_content_publish", "instagram_business_manage_comments",
            "instagram_business_manage_messages",
        ],
        # The ordinary Page connection asks only for permissions that already have Advanced
        # Access. Messaging is a separate widening step while Meta reviews that permission, so an
        # unrelated read, publish, comment, hashtag, mention, or shopping use is never blocked by
        # an unapproved message scope.
        "page-tools": [
            "instagram_basic", "instagram_manage_insights", "instagram_content_publish",
            "instagram_manage_comments",
            "instagram_shopping_tag_products", "pages_show_list", "pages_read_engagement",
            "business_management",
        ],
        "page-messages": [
            "instagram_basic", "instagram_manage_insights", "instagram_content_publish",
            "instagram_manage_comments", "instagram_shopping_tag_products", "pages_show_list",
            "pages_read_engagement", "business_management", "instagram_manage_messages",
            "pages_messaging",
        ],
    },
    client_id_setting="instagram_client_id",
    client_secret_setting="instagram_client_secret",
    issued_token=_META_ISSUED_TOKEN,
    category="Social media",
    summary=(
        "Your Instagram media, comments and insights, plus publishing to your account."
    ),
    base_url=_INSTAGRAM_BASE,
    docs_url="https://developers.facebook.com/documentation/instagram-platform/instagram-api-with-instagram-login",
    consent_notice="Instagram will ask you to sign in to the professional account that you want to connect.",
    auth_params={"enable_fb_login": "false"},
    scope_separator=",",
    long_lived_exchange_style="instagram",
    default_capability_name="manage",
    review_fallback_authorization_method="facebook-page",
    review_scopes=(
        ("instagram-login", (
            "instagram_business_content_publish", "instagram_business_manage_comments",
            "instagram_business_manage_messages",
        )),
        ("page-messages", ("instagram_manage_messages", "pages_messaging")),
    ),
    review_refusal=_META_PERMISSION_REFUSAL,
    app_reviewer="Meta",
    legacy_authorization_method="facebook-page",
    authorization_methods=(
        OAuthAuthorizationMethod(
            name="instagram-login", display_name="Instagram Login",
            capabilities=("read", "post", "manage"), connection_name="instagram",
            description=(
                "Connect an Instagram Professional account directly. A Facebook Page is not required."
            ),
            review_key="instagram-login",
            review_notices=((
                "instagram-login",
                "Meta review is not complete, so this method currently works only for accounts with an app role.",
            ),),
        ),
        OAuthAuthorizationMethod(
            name="facebook-page", display_name="Facebook Page tools",
            capabilities=("page-tools", "page-messages"), connection_name="instagram-page-tools",
            description=(
                "Facebook Page tools require an Instagram Professional account that is linked "
                "to a Facebook Page. This authorization is separate from Instagram Login."
            ),
            review_notices=((
                "page-messages",
                "Instagram messaging is an optional permission that Meta is still reviewing.",
            ),),
            review_capability_rollouts=(("page-messages", "page-messages", "page-tools"),),
            action_label="Enable Facebook Page tools",
            missing_message=(
                "This tool requires Facebook Page authorization and an Instagram Professional "
                "account linked to that Page."
            ),
            capability_intros=((
                "page-tools",
                "Also supports core Instagram access through the linked Page. Adds these Page-only tools:",
            ),),
            capability_details=(("page-tools", (
                "Search hashtags and read recent or top hashtag media",
                "Discover another professional account by username",
                "Read media, comments and tags that mention your account",
                "Search the linked product catalog and inspect product appeals",
                "Read this account's recently searched hashtags",
            )), ("page-messages", (
                "Read and reply to Instagram Direct messages",
            ))),
            capability_labels=(
                ("page-tools", "Facebook Page tools"),
                ("page-messages", "Facebook Page tools + messages"),
            ),
            capability_help=(
                ("page-tools", (
                    "Connect with the approved Page permissions. Instagram Direct messages are not included."
                )),
                ("page-messages", (
                    "Connect with Facebook Page tools and Instagram Direct message access."
                )),
            ),
            capability_review_help=(("page-messages", (
                "Also request Instagram Direct message access. Meta review is still in progress, "
                "so normal customer accounts might not be able to grant it yet."
            )),),
            capability_action_labels=(("page-messages", "Enable Instagram messages"),),
            scope_aliases=(
                ("instagram_business_basic", "instagram_basic"),
                ("instagram_business_manage_insights", "instagram_manage_insights"),
                ("instagram_business_content_publish", "instagram_content_publish"),
                ("instagram_business_manage_comments", "instagram_manage_comments"),
                ("instagram_business_manage_messages", "instagram_manage_messages"),
            ),
            scope_riders=("pages_read_engagement",),
            scope_riders_by_scope=(("instagram_business_manage_messages", "pages_messaging"),),
            overrides=(
                ("auth_uri", _META_AUTH), ("token_uri", _META_TOKEN),
                ("client_id_setting", "meta_client_id"),
                ("client_secret_setting", "meta_client_secret"),
                ("appsecret_proof", True),
                ("base_url", _META_BASE),
                ("docs_url", "https://developers.facebook.com/documentation/instagram-platform/instagram-api-with-facebook-login"),
                ("consent_notice", _META_CONSENT_NOTICE), ("auth_params", {}),
                ("scope_separator", " "), ("long_lived_exchange", True),
                ("long_lived_exchange_style", ""),
                ("identity_path", ""), ("identity_id_path", ""),
                ("identity_label_path", ""), ("identity_required", False), ("identity_is_handle", False),
                ("discover_path", "/me/accounts?fields=instagram_business_account{id,username}"),
                ("discover_key", "data"),
                ("discover_paging", "graph"), ("discover_page_size", 100),
                ("discover_id_field", "instagram_business_account.id"),
                ("discover_label_field", "instagram_business_account.username"),
                ("discover_extra_path", "/me/businesses?fields=owned_pages{instagram_business_account{id,username}},client_pages{instagram_business_account{id,username}}"),
                ("discover_extra_list_paths", _META_BIZ_PAGE_LISTS),
                ("discovery_required", True),
                ("empty_resource_detail", (
                    "No usable Instagram Professional account was returned. Confirm that the "
                    "account is linked to a Facebook Page that you can manage."
                )),
                ("call_token_field", "page_access_token"),
                ("resource_token_path", "/me/accounts?fields=id,access_token,instagram_business_account{id}"),
                ("resource_token_id_field", "instagram_business_account.id"),
                ("resource_token_value_field", "access_token"),
                ("resource_token_context_fields", (("page_id", "id"),)),
                ("resource_token_extra_path", "/me/businesses?fields=owned_pages{id,access_token,instagram_business_account{id}},client_pages{id,access_token,instagram_business_account{id}}"),
                ("resource_token_extra_list_paths", _META_BIZ_PAGE_LISTS),
                ("resource_setup_method", "POST"),
                ("resource_setup_path", "/{page_id}/subscribed_apps"),
                ("resource_setup_scope", "pages_messaging"),
                ("resource_setup_payload", (("subscribed_fields", "messages,messaging_postbacks"),)),
                ("probe_path", "/me?fields=id,name"),
            ),
        ),
    ),
    resource_label="account",
    resource_label_plural="accounts",
    identity_is_handle=True,
    identity_path="/me?fields=user_id,username",
    identity_id_path="user_id",
    identity_label_path="username",
    identity_required=True,
    identity_missing_detail=(
        "No usable Instagram Professional account was returned. Confirm that the account is a "
        "Business or Creator account, then connect again."
    ),
    probe_path="/me?fields=user_id,username",
)

META_ADS = OAuthProvider(
    service="meta-ads",
    display_name="Meta Ads",
    auth_uri=_META_AUTH,
    token_uri=_META_TOKEN,
    # business_management is in BOTH capabilities, not just manage: /me/adaccounts is a Business
    # asset listing, so without it a read-only connect consents fine and then has nothing to pick.
    # Unlike Google Ads this needs no second credential — Meta has no developer-token equivalent, so
    # a connect here yields a callable tool on its own.
    scopes={
        "read": ["ads_read", "business_management"],
        "manage": ["ads_read", "business_management", "ads_management"],
    },
    client_id_setting="meta_client_id",
    client_secret_setting="meta_client_secret",
    appsecret_proof=True,
    issued_token=_META_ISSUED_TOKEN,
    category="Advertising",
    summary=(
        "Ad accounts, campaigns and performance across Facebook and Instagram, with full campaign management."
    ),
    base_url=_META_BASE,
    docs_url="https://developers.facebook.com/docs/marketing-apis",
    consent_notice=_META_CONSENT_NOTICE,
    auth_params={},
    long_lived_exchange=True,
    resource_label="ad account",
    resource_label_plural="ad accounts",
    # Returns act_<id> together with the account's name, so the picker shows "Acme Pty Ltd"
    # rather than an opaque number — no enrichment pass needed, unlike Google Ads.
    discover_path="/me/adaccounts?fields=id,name,account_id",
    discover_key="data",
    discover_paging="graph",
    discover_page_size=100,  # Graph's default page is 25
    discover_id_field="id",
    discover_label_field="name",
    probe_path="/me?fields=id,name",
)

# The user pastes an API key instead of consenting through an OAuth app treg owns. Same connect
# mechanic as Slack's bot token — verify against a probe, store as an env secret, auto-provision the
# tool — differing only in the header (or query param) the key rides in and the "where do I get a
# key" copy. A key provider needs nothing from treg, so it is always offerable (is_configured=True).
# No `scopes`: there is no consent screen to size, so the marketplace card leans on `summary`.

APOLLO = OAuthProvider(
    service="apollo",
    display_name="Apollo.io",
    auth_kind="key",
    token_label="API key",
    token_placeholder="your Apollo API key",
    token_header="X-Api-Key",
    token_format="{secret}",  # raw key, no Bearer prefix
    setup_url="https://developers.apollo.io/keys",
    setup_action_label="Get your Apollo API key",
    setup_steps=(
        "Sign in to Apollo and open Settings → Integrations → API.",
        "Create an API key (a master key reaches every endpoint) and copy it.",
    ),
    setup_note="Enrichment calls spend Apollo credits; the health check does not.",
    auth_uri="", token_uri="",
    scopes={},
    client_id_setting="", client_secret_setting="",
    category="Enrichment",
    summary="Enrich people and companies and search Apollo's 200M+ B2B contact database.",
    base_url="https://api.apollo.io/api/v1",
    docs_url="https://docs.apollo.io/reference/authentication",
    # Free auth check. It answers HTTP 200 even for a BAD key ({"healthy":true,"is_logged_in":false});
    # validity is the is_logged_in field, so the probe must read it, not the status.
    probe_path="/auth/health",
    token_verify_field="is_logged_in",
)

PDL = OAuthProvider(
    service="pdl",
    display_name="People Data Labs",
    auth_kind="key",
    token_label="API key",
    token_placeholder="your People Data Labs API key",
    token_header="X-Api-Key",
    token_format="{secret}",
    setup_url="https://dashboard.peopledatalabs.com/main/api-keys",
    setup_action_label="Get your People Data Labs API key",
    setup_steps=(
        "Sign in to the People Data Labs dashboard and open API Keys.",
        "Copy your API key.",
    ),
    setup_note="Enrichment and search spend credits; the autocomplete health check is free.",
    auth_uri="", token_uri="",
    scopes={},
    client_id_setting="", client_secret_setting="",
    category="Enrichment",
    summary="Enrich a person or company, or search PDL's people and company datasets.",
    base_url="https://api.peopledatalabs.com/v5",
    docs_url="https://docs.peopledatalabs.com/docs/authentication",
    probe_path="/autocomplete?field=title&text=data",  # Autocomplete API is free (no credits)
)

THESWARM = OAuthProvider(
    service="theswarm",
    display_name="The Swarm",
    auth_kind="key",
    token_label="API key",
    token_placeholder="your The Swarm API key",
    token_header="x-api-key",
    token_format="{secret}",
    setup_url="https://app.theswarm.com/team-settings/api",
    setup_action_label="Get your The Swarm API key",
    setup_steps=(
        "Sign in to The Swarm as a Team owner or admin on a Premium plan or trial.",
        "Open Team Settings, then API, and click Generate API Key.",
        "Copy the key.",
    ),
    setup_note="Profile and company fetches spend 1 credit per record returned; search and the usage check are free.",
    auth_uri="", token_uri="",
    scopes={},
    client_id_setting="", client_secret_setting="",
    category="Enrichment",
    summary="Search and enrich people and companies, and find who in your team's network knows them.",
    base_url="https://bee.theswarm.com",
    docs_url="https://docs.theswarm.com/docs/getting-started/quickstart",
    probe_path="/credits/usage",  # free; an invalid key gets a 401 here
)

AKTA = OAuthProvider(
    service="akta",
    display_name="Akta by Wokelo",
    auth_kind="key",
    token_label="API key",
    token_placeholder="your Akta API key",
    token_header="x-api-key",
    token_format="{secret}",
    setup_url="https://akta.pro",
    setup_action_label="Get your Akta API key",
    setup_steps=(
        "Request an API key for your Akta account (support@akta.pro).",
        "Paste it here.",
    ),
    setup_note="Company enrichment spends credits; company search is free.",
    auth_uri="", token_uri="",
    scopes={},
    client_id_setting="", client_secret_setting="",
    category="Enrichment",
    summary="Company intelligence — enrichment, industry resolution, reviews and news monitoring.",
    # base_url is api.akta.pro/api and every path carries its OWN /v1 prefix, so the effective path is
    # /api/v1/…. Setting base_url to /api/v1 would double the version to /api/v1/v1.
    base_url="https://api.akta.pro/api",
    docs_url="https://docs.akta.pro",
    # Trailing slash matters: /company/search (no slash) 307-redirects to /company/search/, and we
    # don't follow redirects with the key attached. Hitting the slashed path directly returns a clean
    # 401 {"detail":"Invalid API key"} for a bad key.
    probe_path="/v1/company/search/?query=canva.com",
)

AIRSCALE = OAuthProvider(
    service="airscale",
    display_name="Airscale",
    auth_kind="key",
    token_label="API key",
    token_placeholder="your Airscale API key",
    token_header="Authorization",
    token_format="Bearer {secret}",
    # Airscale's firewall answers 403 (Cloudflare 1010) to library defaults such as Python-urllib.
    required_headers=(("User-Agent", "treg/1.0 (+https://treg.to)"),),
    setup_url="https://app.airscale.io/?tab=key",
    setup_action_label="Get your Airscale API key",
    setup_steps=(
        "Sign in to Airscale.",
        "Open Settings → API keys and copy your workspace API key.",
    ),
    setup_note="Checking the credit balance is free; successful work email, personal email, and mobile lookups spend credits.",
    auth_uri="", token_uri="", scopes={},
    client_id_setting="", client_secret_setting="",
    category="Enrichment",
    summary="Find work emails, personal emails, and mobile phone numbers.",
    base_url="https://api.airscale.io/v1",
    docs_url="https://docs.airscale.io/api-reference/api-overview",
    probe_path="/credits",
    probe_method="POST",
    probe_json={},
)

HUNTER = OAuthProvider(
    service="hunter",
    display_name="Hunter",
    auth_kind="key",
    token_label="API key",
    token_placeholder="your Hunter API key",
    # Hunter accepts the key as ?api_key=…, an X-API-KEY header, or a Bearer header. Use the header
    # so the key never lands in a URL (the proxy records request paths; a query key could leak there).
    token_header="X-API-KEY",
    token_format="{secret}",
    setup_url="https://hunter.io/api-keys",
    setup_action_label="Get your Hunter API key",
    setup_steps=(
        "Sign in to Hunter and open API → API Keys.",
        "Copy your API key.",
    ),
    setup_note="Searches and verifications spend credits; the account check is free.",
    auth_uri="", token_uri="",
    scopes={},
    client_id_setting="", client_secret_setting="",
    category="Enrichment",
    summary="Find and verify professional email addresses, and enrich people and companies.",
    base_url="https://api.hunter.io/v2",
    docs_url="https://hunter.io/api-documentation/v2",
    probe_path="/account",  # free — consumes no search/verification/enrichment credits
)

DANSUGC = OAuthProvider(
    service="dansugc",
    display_name="DansUGC",
    auth_kind="key",
    token_label="API key",
    token_placeholder="dsk_…",
    # Bearer header only; DansUGC accepts no query-param key.
    token_header="Authorization",
    token_format="Bearer {secret}",
    setup_url="https://dansugc.com/dashboard/api-keys?utm_source=treg",
    setup_action_label="Get your DansUGC API key",
    setup_steps=(
        "Sign in to DansUGC (any plan) and open Dashboard → Developers.",
        "Create a secret key (it starts with dsk_) and copy it; it is shown once.",
    ),
    setup_note="Any DansUGC account's key covers these B-roll endpoints. Licensing a clip spends "
               "account credits; search, filters, clip details and the key check are free.",
    auth_uri="", token_uri="",
    scopes={},
    client_id_setting="", client_secret_setting="",
    category="Advertising",
    summary="Search and license real-human UGC reaction clips (never AI) for ads and organic posts.",
    base_url="https://dansugc.com/api/v1",
    docs_url="https://dansugc.com/docs",
    probe_path="/broll/filters",  # free, read-only — a bad key gets 401 {"error":"Invalid API key"}
)


MOBIUSENGINE_JOBS = OAuthProvider(
    service="mobiusengine-jobs",
    display_name="MobiusEngine.ai Jobs Data",
    auth_kind="key",
    token_label="API key",
    token_placeholder="your MobiusEngine.ai Jobs Data API key",
    # The key rides in x-api-key (Authorization: Bearer is accepted too); the header keeps it out of logged URLs.
    token_header="x-api-key",
    token_format="{secret}",
    setup_url="https://jobs.mobiusengine.ai/login?utm_source=treg&utm_medium=connect",
    setup_action_label="Get your MobiusEngine.ai Jobs Data API key",
    setup_steps=(
        "Open jobs.mobiusengine.ai and sign in with Google. New accounts start with a 10 cent credit; add your LinkedIn profile on the account page, or the key answers 403 profile_required.",
        "Copy the API key shown on your first sign-in (it is shown once; more can be made under API keys).",
        "Add funds on your account page (jobs.mobiusengine.ai/app) when the credit is used: calls are charged per job from that balance.",
    ),
    setup_note="Billed per job from a prepaid balance. The balance, usage, meta and rates routes are free.",
    auth_uri="", token_uri="",
    scopes={},
    client_id_setting="", client_secret_setting="",
    category="Jobs data",
    summary="Search and count open jobs from employers' own career sites, including Workday, Greenhouse, Lever, Ashby and SmartRecruiters, with an optional 300-character description preview.",
    base_url="https://jobs-api.arihaan.ai",
    docs_url="https://jobs.mobiusengine.ai/docs?utm_source=treg&utm_medium=docs",
    probe_path="/v1/balance",  # free; a bad or missing key gets HTTP 401 {"error": {"code": "unauthorized", ...}}
)

# Keyless: the Job Board API answers every GET without authentication, so there is nothing to
# connect or probe. Rows are `platform_auth: anonymous`; no EU host is listed.
GREENHOUSE = OAuthProvider(
    service="greenhouse",
    display_name="Greenhouse Job Board",
    auth_kind="public",
    auth_uri="", token_uri="",
    scopes={},
    client_id_setting="", client_secret_setting="",
    category="Jobs data",
    summary="List a company's open jobs, departments and offices from its Greenhouse job board, with pay ranges and application questions.",
    base_url="https://boards-api.greenhouse.io/v1",
    docs_url="https://docs.greenhouse.io/job-board.html",
)

ANYAPI = OAuthProvider(
    service="anyapi",
    display_name="AnyAPI",
    auth_kind="key",
    token_label="API key",
    token_placeholder="your AnyAPI key",
    # AnyAPI accepts the key as `X-API-Key` or `Authorization: Bearer`. Use the header form so the
    # key never lands in a URL; the query-param form does not exist here at all.
    token_header="X-API-Key",
    token_format="{secret}",
    setup_url="https://getanyapi.com/dashboard",
    setup_action_label="Get your AnyAPI key",
    setup_steps=(
        "Sign in at getanyapi.com/dashboard and open API keys.",
        "Copy your key (it starts with aa_live_).",
        "No card is needed to start: POST https://api.getanyapi.com/agent/signup returns a "
        "free trial key with starter credit and no account at all.",
    ),
    setup_note=(
        "One USD wallet, pay per request, no subscription. Every run reports its exact charge as "
        "`costUsd`; a request that no source could serve is not charged. `GET /v1/balance` is free."
    ),
    auth_uri="", token_uri="",
    scopes={},
    client_id_setting="", client_secret_setting="",
    category="Social media",
    summary=(
        "Normalized social, search, maps, commerce and web-scrape data across 362 endpoints, "
        "priced per request in USD with automatic failover between sources."
    ),
    base_url="https://api.getanyapi.com",
    docs_url="https://getanyapi.com/docs",
    probe_path="/v1/balance",  # free — reads the wallet, runs nothing and charges nothing
)

SUMBLE = OAuthProvider(
    service="sumble", display_name="Sumble", auth_kind="key",
    token_label="API key", token_placeholder="your Sumble API key",
    token_header="Authorization", token_format="Bearer {secret}",
    setup_url="https://sumble.com/account/api-keys",
    setup_action_label="Get your Sumble API key",
    setup_steps=("Sign in to Sumble and open Account → API keys.",
                 "Create an API key and copy it before closing the dialog."),
    setup_note="Connect your own key for the full API, including workspace lists, signals and asynchronous people requests. Connection verification uses a free technology-search miss.",
    auth_uri="", token_uri="", scopes={}, client_id_setting="", client_secret_setting="",
    category="Enrichment",
    summary="Find organizations, people, jobs and teams, and explore company technologies and signals.",
    base_url="https://api.sumble.com/v9", docs_url="https://docs.sumble.com/api/api",
    probe_path="/technologies/find", probe_method="POST",
    probe_json={"query": "treg-nonexistent-probe-20260909"},
    # Bogus Bearer 401; valid key 200 with credits_used=0.
)

MOLTSETS = OAuthProvider(
    service="moltsets", display_name="MoltSets", auth_kind="key",
    token_label="API key", token_placeholder="ms_…",
    token_header="Authorization", token_format="Bearer {secret}",
    # Required on every API call. Pin a descriptive value for connection
    # probes and all BYOK/platform calls instead of relying on httpx's incidental default.
    required_headers=(("User-Agent", "treg/1.0 (+https://treg.to)"),),
    setup_url="https://app.moltsets.com/dashboard/api_keys",
    setup_action_label="Get your MoltSets API key",
    setup_steps=("Sign in to MoltSets and open the API Keys dashboard.",
                 "Create an API key and copy it."),
    setup_note="Successful data matches consume enrichment or search records; misses and connection verification are free. Phone hits also consume a phone token.",
    auth_uri="", token_uri="", scopes={}, client_id_setting="", client_secret_setting="",
    category="Enrichment",
    summary="Search and enrich people and companies, resolve contact details, and create audience identifiers.",
    base_url="https://api.moltsets.com/api/v1/tools",
    docs_url="https://docs.moltsets.com/",
    probe_path="/get_account", probe_method="POST", probe_json={},
    # Bogus Bearer 401; valid key 200. Account calls consume no records.
)

OPENMART = OAuthProvider(
    service="openmart", display_name="Openmart", auth_kind="key",
    token_label="API key", token_placeholder="your Openmart API key",
    token_header="Authorization", token_format="Bearer {secret}",
    setup_url="https://app.openmart.com/",
    setup_action_label="Get your Openmart API key",
    setup_steps=("Sign in to Openmart and open the API settings.",
                 "Create an API key and copy it."),
    setup_note="Searches and enrichment consume account credits. Batch tasks can charge after submission; connection verification is free.",
    auth_uri="", token_uri="", scopes={}, client_id_setting="", client_secret_setting="",
    category="Enrichment",
    summary="Search and enrich businesses, find decision makers and contact details, and detect technologies.",
    base_url="https://api.openmart.ai", docs_url="https://app.openmart.com/api-docs",
    probe_path="/api/v2/credit-balance", probe_method="GET",
    # Missing and bogus Bearer keys returned 401; a valid key returned 200.
)

HARVESTAPI = OAuthProvider(
    service="harvestapi", display_name="HarvestAPI", auth_kind="key",
    token_label="API key", token_placeholder="your HarvestAPI API key",
    token_header="X-API-Key", token_format="{secret}",
    setup_url="https://harvestapi.io/",
    setup_action_label="Get your HarvestAPI API key",
    setup_steps=("Sign in to HarvestAPI and open Dashboard → API keys.",
                 "Create an API key and paste it here."),
    setup_note="LinkedIn data and enrichment using an API key. Connection verification is free.",
    auth_uri="", token_uri="", scopes={}, client_id_setting="", client_secret_setting="",
    category="Enrichment",
    summary="Retrieve LinkedIn profiles, companies, jobs, posts and ads, and find leads and emails.",
    base_url="https://api.harvestapi.io", docs_url="https://docs.harvestapi.io",
    probe_path="/users/my-api-user",  # Internal only; bad key 401, valid key 200.
)

FETCHINIO = OAuthProvider(
    service="fetchinio", display_name="Fetchin", auth_kind="key",
    token_label="API key", token_placeholder="your Fetchin API key",
    token_header="X-API-Key", token_format="{secret}",
    setup_url="https://fetchin.io/dashboard",
    setup_action_label="Get your Fetchin API key",
    setup_steps=("Sign in to Fetchin and open the API keys section.",
                 "Create or copy an API key and paste it here."),
    setup_note=("LinkedIn profile, company, post and engagement calls consume account credits. "
                "Connection verification reads the free subscription endpoint."),
    auth_uri="", token_uri="", scopes={}, client_id_setting="", client_secret_setting="",
    category="Enrichment",
    summary="Retrieve public LinkedIn profiles, companies, posts, comments and reactions.",
    base_url="https://api.fetchin.io", docs_url="https://docs.fetchin.io/",
    probe_path="/api/v1/subscription",
)

SIXTYFOUR = OAuthProvider(
    service="sixtyfour", display_name="Sixtyfour AI", auth_kind="key",
    token_label="API key", token_placeholder="your Sixtyfour API key",
    token_header="x-api-key", token_format="{secret}",
    setup_url="https://app.sixtyfour.ai",
    setup_action_label="Get your Sixtyfour API key",
    setup_steps=("Sign in to Sixtyfour and open Settings → API Keys.",
                 "Create an API key for your team and paste it here."),
    setup_note="Research, search, and contact tools consume Sixtyfour credits. Connection verification is free.",
    auth_uri="", token_uri="", scopes={}, client_id_setting="", client_secret_setting="",
    category="Enrichment",
    summary="Research people and companies, search for prospects, and find or verify contact details.",
    base_url="https://api.sixtyfour.ai", docs_url="https://docs.sixtyfour.ai/introduction",
    probe_path="/check-balance",
)

LEADOCEAN = OAuthProvider(
    service="leadocean", display_name="LeadOcean", auth_kind="key",
    token_label="API key", token_placeholder="your LeadOcean API key",
    token_header="x-api-key", token_format="{secret}",
    setup_url="https://leadocean.io/", setup_action_label="Get your LeadOcean API key",
    setup_steps=("Sign in to LeadOcean and copy an API key.", "Paste the key here."),
    setup_note="Search and enrichment consume provider records. Connection verification is free.",
    auth_uri="", token_uri="", scopes={}, client_id_setting="", client_secret_setting="",
    category="Enrichment", summary="Search and enrich people and companies, and find contact details.",
    base_url="https://api.leadocean.io", docs_url="https://leadocean.io/docs",
    probe_path="/v1/account",
)

BLITZAPI = OAuthProvider(
    service="blitzapi", display_name="BlitzAPI", auth_kind="key",
    token_label="API key", token_placeholder="your BlitzAPI API key",
    token_header="x-api-key", token_format="{secret}",
    setup_url="https://app.blitz-api.ai",
    setup_action_label="Get your BlitzAPI API key",
    setup_steps=("Sign in to BlitzAPI and open API Keys.",
                 "Create or copy a key and paste it here."),
    setup_note="Search and enrichment use your monthly record allowance. Connection verification is free.",
    auth_uri="", token_uri="", scopes={}, client_id_setting="", client_secret_setting="",
    category="Enrichment",
    summary="Search people, companies and jobs; enrich profiles and find verified work emails or US phones.",
    base_url="https://api.blitz-api.ai", docs_url="https://docs.blitz-api.ai/",
    probe_path="/v2/account/key-info",
)

DROPLEADS = OAuthProvider(
    service="dropleads", display_name="Dropleads", auth_kind="key",
    token_label="API key", token_placeholder="your Dropleads API key",
    token_header="X-API-Key", token_format="{secret}",
    setup_url="https://app.dropleads.io/",
    setup_action_label="Get your Dropleads API key",
    setup_steps=("Sign in to Dropleads and open the API section.",
                 "Create or copy an API key and paste it here."),
    setup_note=("People and company searches, enrichment, email finding and verification, and "
                "mobile finding share the account's credit balance. Connection verification is free."),
    auth_uri="", token_uri="", scopes={}, client_id_setting="", client_secret_setting="",
    category="Enrichment",
    summary="Search and enrich people and companies, find work emails and mobiles, and verify emails.",
    base_url="https://prime.dropleads.io",
    docs_url="https://dropleads.readme.io/",
    probe_path="/api/v2/prime-db/credits/balance",
    catalog_targets=(
        CatalogTarget(host="api.dropleads.io", base_url="https://api.dropleads.io"),
    ),
    extra_tools=(
        {"suffix": "contact",
         "base_url": "https://api.dropleads.io",
         "examples": [
             {"method": "POST", "path": "/email-finder",
              "note": "Find a work email from first_name, last_name and company_domain or company_name."},
             {"method": "POST", "path": "/mobile-finder",
              "note": "Find a mobile number from linkedin_url."},
             {"method": "POST", "path": "/email-verifier",
              "note": "Verify one email address."},
         ]},
    ),
)

QUICKENRICH = OAuthProvider(
    service="quickenrich", display_name="QuickEnrich", auth_kind="key",
    token_label="API key", token_placeholder="your QuickEnrich API key",
    token_header="Authorization", token_format="Bearer {secret}",
    setup_url="https://app.quickenrich.io/docs",
    setup_action_label="Get your QuickEnrich API key",
    setup_steps=("Sign in to QuickEnrich and copy your API key.",
                 "If no key is available, contact QuickEnrich support as described in its API docs."),
    setup_note="Free contact discovery, then selective email or phone enrichment. Free, Starter and Growth API credits reset monthly; GTM Unlimited includes unlimited API credits. Connection verification is free.",
    auth_uri="", token_uri="", scopes={}, client_id_setting="", client_secret_setting="",
    category="Enrichment",
    summary="Discover business contacts for free, find emails and phones, and search companies.",
    base_url="https://app.quickenrich.io", docs_url="https://app.quickenrich.io/docs",
    probe_path="/api/employees/contact-finder", probe_method="POST",
    probe_json={"company_url": {"include": ["treg-probe-nonexistent.invalid"], "exclude": []}, "per_page": 1},
    # Bad key 401; valid free key 200, credits_used=0.
)

PROSPEO = OAuthProvider(
    service="prospeo", display_name="Prospeo", auth_kind="key",
    token_label="API key", token_placeholder="your Prospeo API key",
    token_header="X-KEY", token_format="{secret}",
    setup_url="https://app.prospeo.io/",
    setup_action_label="Get your Prospeo API key",
    setup_steps=("Sign in to Prospeo and open the API key settings.",
                 "Create or copy an API key and paste it here."),
    setup_note=("People and company search and enrichment share the account's monthly credits. "
                "Connection verification reads account information for free."),
    auth_uri="", token_uri="", scopes={}, client_id_setting="", client_secret_setting="",
    category="Enrichment",
    summary="Search and enrich people and companies, including verified work emails and mobiles.",
    base_url="https://api.prospeo.io", docs_url="https://prospeo.io/api-docs",
    # GET returned 200 for the platform key and 400 INVALID_API_KEY for garbage.
    # The same free route is the capacity collector; Prospeo's data routes are POST, this one is GET.
    probe_path="/account-information", probe_method="GET",
)

AIARK = OAuthProvider(
    service="aiark", display_name="AI Ark", auth_kind="key",
    token_label="API key", token_placeholder="your AI Ark API key",
    token_header="X-TOKEN", token_format="{secret}",
    setup_url="https://app.ai-ark.com/settings/api-management/dashboard",
    setup_action_label="Get your AI Ark API key",
    setup_steps=("Sign in to AI Ark and open the API Management dashboard.",
                 "Create or copy an API key and paste it here."),
    setup_note=("Search and synchronous enrichment use monthly credits. Connection verification "
                "reads the remaining balance for free."),
    auth_uri="", token_uri="", scopes={}, client_id_setting="", client_secret_setting="",
    category="Enrichment",
    summary="Search people and companies, find verified emails and mobiles, and enrich profiles.",
    base_url="https://api.ai-ark.com/api/developer-portal",
    docs_url="https://docs.ai-ark.com/",
    # Missing and bogus keys returned 401; the assigned key returned 200.
    probe_path="/v1/payments/credits", probe_method="GET",
)

WIZA = OAuthProvider(
    service="wiza", display_name="Wiza", auth_kind="key",
    token_label="API key", token_placeholder="your Wiza API key",
    token_header="Authorization", token_format="Bearer {secret}",
    setup_url="https://wiza.co/app/settings/api",
    setup_action_label="Get your Wiza API key",
    setup_steps=("Sign in to Wiza and open Settings → API.",
                 "Generate or copy an API key and paste it here."),
    setup_note=("Search and enrich people and companies with prepaid API credits. "
                "Connection verification reads the API credit balance for free."),
    auth_uri="", token_uri="", scopes={}, client_id_setting="", client_secret_setting="",
    category="Enrichment",
    summary="Search professional profiles and companies, enrich company data, and run contact reveal jobs.",
    base_url="https://wiza.co", docs_url="https://docs.wiza.co/",
    # A bogus Bearer key returned 401; the assigned key returned 200.
    # This route is internal and is also the free capacity collector.
    probe_path="/api/meta/credits", probe_method="GET",
)

LIMADATA = OAuthProvider(
    service="limadata", display_name="LimaData", auth_kind="key",
    token_label="API key", token_placeholder="your LimaData API key",
    token_header="x-api-key", token_format="{secret}",
    setup_url="https://app.limadata.com/",
    setup_action_label="Get your LimaData API key",
    setup_steps=("Sign in to LimaData and open the API key settings.",
                 "Create or copy an API key and paste it here."),
    setup_note=("Search, enrichment, contact lookup and research use one credit balance. "
                "Connection verification sends an invalid empty search request, which costs no credits."),
    auth_uri="", token_uri="", scopes={}, client_id_setting="", client_secret_setting="",
    category="Enrichment",
    summary="Enrich people and companies, find contact details, search a B2B database, and research the web.",
    base_url="https://api.limadata.com", docs_url="https://api.limadata.com/docs/basic_v2",
    # POST with {} is a free 400 for the assigned key and 401 for a bogus key.
    probe_path="/api/v1/search/web", probe_method="POST", probe_json={},
    probe_reject_statuses=(401, 403),
)

GETLEADSIO = OAuthProvider(
    service="getleadsio", display_name="GetLeads.io", auth_kind="key",
    token_label="API key", token_placeholder="your GetLeads.io API key",
    token_header="Authorization", token_format="Bearer {secret}",
    setup_url="https://app.getleads.io/",
    setup_action_label="Get your GetLeads.io API key",
    setup_steps=("Sign in to GetLeads.io and open the API-key settings.",
                 "Create or copy an API key and paste it here."),
    setup_note=("Search, enrichment and lookups use plan credits. Connection verification reads "
                "the fair-use and remaining-credit status for free."),
    auth_uri="", token_uri="", scopes={}, client_id_setting="", client_secret_setting="",
    category="Enrichment",
    summary="Search a business-contact database, enrich people, and find company contacts and signals.",
    base_url="https://app.getleads.io", docs_url="https://www.getleads.io/docs/",
    # Bogus Bearer 401; valid key 200; the documented route costs zero credits.
    probe_path="/api/v1/usage/fair-use", probe_method="GET",
)

SCRUBBY = OAuthProvider(
    service="scrubby", display_name="Scrubby", auth_kind="key",
    token_label="API key", token_placeholder="your Scrubby API key",
    token_header="x-api-key", token_format="{secret}",
    # Scrubby's edge rejects Python's default urllib User-Agent before the request reaches the API.
    # Pin a descriptive value for probes and all BYOK/platform calls; required_headers intentionally
    # overwrites any caller-supplied User-Agent.
    required_headers=(("User-Agent", "treg/1.0 (+https://treg.to)"),),
    setup_url="https://app.scrubby.io/",
    setup_action_label="Get your Scrubby API key",
    setup_steps=("Sign in to Scrubby and open the API settings.",
                 "Copy your API key and paste it here."),
    setup_note=("Quick verification costs one credit per fresh address; deep verification costs "
                "three. Connection verification uses a free nonexistent-result lookup."),
    auth_uri="", token_uri="", scopes={}, client_id_setting="", client_secret_setting="",
    category="Enrichment",
    summary="Verify email deliverability with quick or 72-hour deep verification.",
    base_url="https://api.scrubby.io", docs_url="https://docs.scrubby.io/",
    probe_path="/fetch_bulk_results", probe_method="POST",
    probe_json={"identifier": "treg-probe-not-found"},
    token_ok_field="detail",
    token_ok_value="No results found for this identifier.",
    probe_reject_statuses=(401, 403),
)

ZEROBOUNCE = OAuthProvider(
    service="zerobounce", display_name="ZeroBounce", auth_kind="key",
    token_label="API key", token_placeholder="your ZeroBounce API key",
    token_location="query", token_param="api_key", token_format="{secret}",
    setup_url="https://www.zerobounce.net/members/api",
    setup_action_label="Get your ZeroBounce API key",
    setup_steps=("Sign in to ZeroBounce and open the API section.",
                 "Create or copy an API key and paste it here."),
    setup_note=("Single email validation uses one credit for a non-unknown result. Unknown results "
                "are not charged. Connection verification reads API usage for free."),
    auth_uri="", token_uri="", scopes={}, client_id_setting="", client_secret_setting="",
    category="Enrichment",
    summary="Verify email deliverability and inspect validation usage and credit balance.",
    base_url="https://api.zerobounce.net",
    docs_url="https://www.zerobounce.net/docs/email-validation-api-quickstart",
    # No/bogus key returned 403; the assigned key returned 200. Use usage rather
    # than getcredits for connection verification because getcredits reports a bad key as the
    # HTTP-200 sentinel {"Credits": -1}. Dates are a valid closed historical range.
    probe_path="/v2/getapiusage?start_date=2026-01-01&end_date=2026-12-31",
)

DATAGMA = OAuthProvider(
    service="datagma", display_name="Datagma", auth_kind="key",
    token_label="API ID", token_placeholder="your Datagma API ID",
    token_location="query", token_param="apiId", token_format="{secret}",
    setup_url="https://app.datagma.com/user-api",
    setup_action_label="Get your Datagma API ID",
    setup_steps=("Sign in to Datagma and open the API page.",
                 "Copy your API ID and paste it here."),
    setup_note=("Person, company, email, phone and job-change lookups use prepaid credits. "
                "Connection verification reads the balance internally and exposes no account details."),
    auth_uri="", token_uri="", scopes={}, client_id_setting="", client_secret_setting="",
    category="Enrichment",
    summary="Find work emails and mobile numbers, enrich people and companies, and detect job changes.",
    base_url="https://gateway.datagma.net",
    docs_url="https://datagmaapi.readme.io/reference/getting-started-with-your-api",
    # The assigned key returned 200 and a bogus key returned 401. This free
    # account route remains internal; catalog callers never receive its account payload.
    probe_path="/api/ingress/v1/mine", probe_method="GET",
)

TRYKITT = OAuthProvider(
    service="trykitt",
    display_name="Kitt AI",
    auth_kind="key",
    token_label="API key",
    token_placeholder="your Kitt AI API key",
    token_header="x-api-key",
    token_format="{secret}",
    setup_url="https://admin.trykitt.ai/",
    setup_action_label="Get your Kitt AI API key",
    setup_steps=("Sign in to Kitt AI and open API Key in the sidebar.", "Copy your API key."),
    setup_note="Find verified work emails or verify an existing address. Free API access has variable capacity; PAYG charges per found email and per verification, including unknown/catchall results.",
    auth_uri="", token_uri="", scopes={},
    client_id_setting="", client_secret_setting="",
    category="Enrichment",
    summary="Find verified work emails and verify email deliverability, including catch-all addresses.",
    base_url="https://api.trykitt.ai",
    docs_url="https://documenter.getpostman.com/view/479833/2s93m62NHf",
    probe_path="/credit",  # valid zero balance is 200; garbage key is 401.
)

CONTACTOUT = OAuthProvider(
    service="contactout", display_name="ContactOut", auth_kind="key",
    token_label="API token", token_placeholder="your ContactOut API token",
    token_header="token", token_format="{secret}",
    setup_url="https://contactout.com/meeting",
    setup_action_label="Get your ContactOut API token",
    setup_steps=("Request API access from ContactOut and copy your API token.",),
    setup_note="Your own key is billed by ContactOut, never metered by treg. Connection checks use the account stats endpoint.",
    auth_uri="", token_uri="", scopes={}, client_id_setting="", client_secret_setting="",
    category="Enrichment",
    summary="Find work emails, personal emails and phones from LinkedIn; search people and companies.",
    base_url="https://api.contactout.com", docs_url="https://api.contactout.com/",
    probe_path="/v1/stats", token_ok_field="status_code", token_ok_value="200",
    # Garbage token returns HTTP 401; the supplied platform token returns 200.
)


CONTACTOUT_HASHED = OAuthProvider(
    service="contactout-hashed", display_name="ContactOut Hashed Emails", auth_kind="key",
    token_label="API token", token_placeholder="your ContactOut API token",
    token_header="token", token_format="{secret}",
    setup_url="https://contactout.com/meeting",
    setup_action_label="Get your ContactOut API token",
    setup_steps=("Request API access from ContactOut and copy your API token.",),
    setup_note="Your own key is billed by ContactOut, never metered by treg. Connection checks use the account stats endpoint.",
    auth_uri="", token_uri="", scopes={}, client_id_setting="", client_secret_setting="",
    category="Enrichment",
    summary="Hashed personal emails of LinkedIn profiles, for ad platform audience uploads.",
    base_url="https://api.contactout.com", docs_url="https://api.contactout.com/",
    probe_path="/v1/stats", token_ok_field="status_code", token_ok_value="200",
)

ORBISEARCH = OAuthProvider(
    service="orbisearch",
    display_name="OrbiSearch",
    auth_kind="key",
    token_label="API key",
    token_placeholder="your OrbiSearch API key",
    token_header="X-API-Key",
    token_format="{secret}",
    setup_url="https://orbisearch.com/dashboard/api-keys",
    setup_action_label="Get your OrbiSearch API key",
    setup_steps=("Sign in to OrbiSearch and copy an API key from the dashboard.",),
    setup_note="A free credit-balance check verifies the key. Your own key is billed by OrbiSearch.",
    auth_uri="", token_uri="", scopes={}, client_id_setting="", client_secret_setting="",
    category="Enrichment",
    summary="Verify email addresses, find work emails, and enrich companies.",
    base_url="https://api.orbisearch.com",
    docs_url="https://orbisearch.com/docs",
    probe_path="/v1/credits",
)

MILLIONVERIFIER = OAuthProvider(
    service="millionverifier",
    display_name="MillionVerifier",
    auth_kind="key",
    token_label="API key",
    token_placeholder="your MillionVerifier API key",
    token_location="query",
    token_param="api",
    token_format="{secret}",
    setup_url="https://app.millionverifier.com/api",
    setup_action_label="Get your MillionVerifier API key",
    setup_steps=(
        "Sign in to MillionVerifier and open Account settings → API Keys.",
        "Add an API key if needed, make sure it is active, and copy it.",
    ),
    setup_note="Prepaid credits never expire. Risky (unknown and catch-all) results receive automatic credit returns for eligible accounts; the credits check is free.",
    auth_uri="", token_uri="",
    scopes={},
    client_id_setting="", client_secret_setting="",
    category="Enrichment",
    summary="Verify email deliverability and identify catch-all, disposable and role addresses.",
    base_url="https://api.millionverifier.com",
    docs_url="https://developer.millionverifier.com/",
    probe_path="/api/v3/credits",
    # HTTP 200 {result: error, error: apikey_not_found} for a garbage key.
    # Do not require a truthy credits balance: a valid exhausted account can still connect.
    token_reject_field="error",
)

BOUNCEBAN = OAuthProvider(
    service="bounceban",
    display_name="BounceBan",
    auth_kind="key",
    token_label="API key",
    token_placeholder="your BounceBan API key",
    token_header="Authorization",
    token_format="{secret}",
    setup_url="https://bounceban.com/app/api/settings",
    setup_action_label="Get your BounceBan API key",
    setup_steps=(
        "Sign in to BounceBan and open API settings.",
        "Create or copy an API key and paste it here.",
    ),
    setup_note=("Each completed API verification normally uses one prepaid credit. "
                "The free account probe checks the verification-credit balance."),
    auth_uri="", token_uri="", scopes={},
    client_id_setting="", client_secret_setting="",
    category="Enrichment",
    summary="Verify email deliverability, including catch-all and protected mailboxes.",
    base_url="https://api.bounceban.com",
    docs_url="https://bounceban.com/public/doc/api.html",
    probe_path="/v1/account",
    catalog_targets=(
        CatalogTarget(host="api-waterfall.bounceban.com",
                      base_url="https://api-waterfall.bounceban.com"),
    ),
    extra_tools=(
        {"suffix": "waterfall", "base_url": "https://api-waterfall.bounceban.com",
         "examples": [{"method": "GET", "path": "/v1/verify/single",
                       "note": "Wait for one email verification result; BYOK only in the catalog."}]},
    ),
)

MINIMAX = OAuthProvider(
    service="minimax",
    display_name="MiniMax",
    auth_kind="token",
    token_label="API key",
    token_placeholder="your MiniMax API key",
    setup_url="https://platform.minimax.io/user-center/basic-information/interface-key",
    setup_action_label="Get your MiniMax API key",
    setup_steps=(
        "Sign in to the MiniMax international platform and open API Keys.",
        "Create a key and copy it.",
    ),
    setup_note="Generation calls are paid; the empty validation probe does not create content.",
    auth_uri="", token_uri="", scopes={},
    client_id_setting="", client_secret_setting="",
    category="AI generation",
    summary="Generate voice, images, and videos from text or source images.",
    base_url="https://api.minimax.io",
    docs_url="https://platform.minimax.io/docs/api-reference/api-overview",
    probe_path="/v2/video_generation",
    probe_method="POST",
    probe_json={},
    probe_reject_statuses=(401, 403),
)

FISHAUDIO = OAuthProvider(
    service="fishaudio",
    display_name="Fish Audio",
    auth_kind="token",
    token_label="API key",
    token_placeholder="your Fish Audio API key",
    setup_url="https://fish.audio/app/api/",
    setup_action_label="Get your Fish Audio API key",
    setup_steps=(
        "Sign in to Fish Audio and open the API page.",
        "Create an API key and copy it.",
    ),
    setup_note="Speech generation is usage-priced; private voice models belong to your Fish account.",
    auth_uri="", token_uri="", scopes={},
    client_id_setting="", client_secret_setting="",
    category="AI generation",
    summary="Generate speech, design voices from descriptions, and create reusable private voices.",
    base_url="https://api.fish.audio",
    docs_url="https://docs.fish.audio/api-reference/introduction",
    probe_path="/model?self=true&page_size=1",
    probe_reject_statuses=(401, 403),
)

AGENTLINE = OAuthProvider(
    service="agentline",
    display_name="AgentLine",
    auth_kind="key",
    token_label="API key",
    token_placeholder="al_live_…",
    token_header="Authorization",
    token_format="Bearer {secret}",
    setup_url="https://agentline.cloud/dashboard",
    setup_action_label="Get your AgentLine API key",
    setup_steps=(
        "Sign in to AgentLine and open Dashboard → API keys.",
        "Create a key (it starts with al_live_) and copy it; it is shown once.",
    ),
    setup_note="Calls, phone numbers and text messages spend your AgentLine balance; agents, "
               "knowledge, contacts, webhooks and the balance check are free.",
    auth_uri="", token_uri="",
    scopes={},
    client_id_setting="", client_secret_setting="",
    category="Other",
    summary="Give an AI agent its own phone number, then have it place calls, answer calls and "
            "send texts.",
    base_url="https://api.agentline.cloud",
    docs_url="https://api.agentline.cloud/docs",
    # Free and read-only. GET /v1/voices is no probe: it answers 200 without a key.
    probe_path="/v1/billing/balance",
    token_verify_field="account_id",
    team_accounts=True,
)

COMPUTESDK = OAuthProvider(
    service="computesdk",
    display_name="ComputeSDK",
    auth_kind="key",
    token_label="API key",
    token_placeholder="your ComputeSDK API key",
    token_header="Authorization",
    token_format="Bearer {secret}",
    setup_url="https://platform.computesdk.com",
    setup_action_label="Get your ComputeSDK API key",
    setup_steps=(
        "Sign in to the ComputeSDK platform and open API keys.",
        "Create an organization API key and copy it.",
    ),
    setup_note="A sandbox spends your ComputeSDK credit for as long as it runs; prices, quotes, dry "
               "runs, commands and files are free.",
    auth_uri="", token_uri="",
    scopes={},
    client_id_setting="", client_secret_setting="",
    category="Other",
    summary="Start a cloud sandbox on one of many hosts, run commands in it, move files in and out, "
            "and open what it serves.",
    base_url="https://platform.computesdk.com",
    docs_url="https://docs.computesdk.com",
    probe_path="/api/v1/billing/balance",
)

OPENROUTER = OAuthProvider(
    service="openrouter",
    display_name="OpenRouter",
    auth_kind="token",
    token_label="API key",
    token_placeholder="your OpenRouter API key",
    setup_url="https://openrouter.ai/settings/keys",
    setup_action_label="Get your OpenRouter API key",
    setup_steps=(
        "Sign in to OpenRouter and open API Keys.",
        "Create a key and copy it.",
    ),
    setup_note="Model calls spend OpenRouter credits; the key-info probe is free.",
    auth_uri="", token_uri="", scopes={},
    client_id_setting="", client_secret_setting="",
    category="AI generation",
    summary="Generate video across many hosted models through one API.",
    base_url="https://openrouter.ai/api/v1",
    docs_url="https://openrouter.ai/docs/guides/overview/multimodal/video-generation",
    probe_path="/key",
)

NAREV = OAuthProvider(
    service="narev",
    display_name="Narev Pricing API",
    auth_kind="public",
    auth_uri="",
    token_uri="",
    scopes={},
    client_id_setting="",
    client_secret_setting="",
    category="Research & public data",
    summary="Compare AI model prices across providers and look up model and provider metadata.",
    base_url="https://api.narev.ai",
    docs_url="https://www.narev.ai/docs/pricing-api/index",
)


TYPESAFE = OAuthProvider(
    service="typesafe",
    display_name="TypeSafe",
    auth_kind="key",
    token_label="API key",
    token_placeholder="your TypeSafe API key",
    # token_header / token_format default to Authorization: Bearer {secret}
    setup_url="https://console.typesafe.ai",
    setup_action_label="Get your TypeSafe API key",
    setup_steps=(
        "Sign in to the TypeSafe API console.",
        "Create an API key and copy it.",
    ),
    setup_note="Billed per input token; listing models is free.",
    auth_uri="", token_uri="",
    scopes={},
    client_id_setting="", client_secret_setting="",
    category="AI generation",
    summary=(
        "Ask Jev typed questions about evidence you supply: a label, a score, a yes/no "
        "probability or where something is in an image. A judge, not a writer."
    ),
    base_url="https://api.typesafe.ai",
    docs_url="https://docs.typesafe.ai",
    # Free: 200 with the account's models for a good key; 401 authentication_error for a bad one.
    probe_path="/v1/models",
)

REPLICATE = OAuthProvider(
    service="replicate",
    display_name="Replicate",
    auth_kind="token",
    token_label="API token",
    token_placeholder="your Replicate API token",
    setup_url="https://replicate.com/account/api-tokens",
    setup_action_label="Get your Replicate API token",
    setup_steps=(
        "Sign in to Replicate and open API tokens.",
        "Copy the default token or create a new token.",
    ),
    setup_note="Predictions are paid; the account probe does not run a model.",
    auth_uri="", token_uri="", scopes={},
    client_id_setting="", client_secret_setting="",
    category="AI generation",
    summary="Run official image and video generation models with a stable prediction API.",
    base_url="https://api.replicate.com/v1",
    docs_url="https://replicate.com/docs/reference/http",
    probe_path="/account",
)

REAPI = OAuthProvider(
    service="reapi",
    display_name="reAPI",
    auth_kind="token",
    token_label="API key",
    token_placeholder="your reAPI API key",
    setup_url="https://reapi.ai/dashboard/api-keys",
    setup_action_label="Get your reAPI API key",
    setup_steps=(
        "Sign in to reAPI and open Dashboard → API Keys.",
        "Create a key and copy it (it is shown once).",
    ),
    setup_note="Generations spend prepaid credits (1 credit = $0.001); the task probe is free.",
    auth_uri="", token_uri="", scopes={},
    client_id_setting="", client_secret_setting="",
    category="AI generation",
    summary="Generate Seedance 2.5 video (with a relaxed content filter) and GPT Image / Gemini images through one async API.",
    base_url="https://reapi.ai/api/v1",
    docs_url="https://reapi.ai/docs",
    # No free account route: a valid key answers the unknown task id with 404, a bad one with 401
    # ({"error":{"code":10003,"message":"Invalid API key."}}).
    probe_path="/tasks/probe",
    probe_reject_statuses=(401, 403),
)

GOOGLE_AI = OAuthProvider(
    service="google-ai",
    display_name="Google AI (Gemini API)",
    auth_kind="key",
    token_label="API key",
    token_placeholder="your Gemini API key",
    token_header="x-goog-api-key",
    token_format="{secret}",
    setup_url="https://aistudio.google.com/apikey",
    setup_action_label="Get your Gemini API key",
    setup_steps=(
        "Sign in to Google AI Studio and open Get API key.",
        "Create a key in a project with billing enabled (image models are paid-tier only).",
    ),
    setup_note=(
        "Calls bill the key's Google Cloud project by token. treg checks the free model list "
        "when you connect the key."
    ),
    auth_uri="", token_uri="", scopes={},
    client_id_setting="", client_secret_setting="",
    category="AI generation",
    summary="Generate and edit images with Gemini 3 Pro Image on Google's own API.",
    base_url="https://generativelanguage.googleapis.com/v1beta",
    docs_url="https://ai.google.dev/gemini-api/docs/image-generation",
    # A bad key answers 400 API_KEY_INVALID, 401 UNAUTHENTICATED (a malformed AQ. key) or 403
    # (none); listing models is free.
    probe_path="/models?pageSize=1",
)

PIAPI = OAuthProvider(
    service="piapi",
    display_name="PiAPI",
    auth_kind="key",
    token_label="API key",
    token_placeholder="your PiAPI API key",
    token_header="X-API-Key",
    token_format="{secret}",
    setup_url="https://piapi.ai/workspace/key",
    setup_action_label="Get your PiAPI API key",
    setup_steps=(
        "Sign in to PiAPI and open the workspace API key page.",
        "Copy your API key.",
    ),
    setup_note="Generations are paid per task; the account-info probe is free.",
    auth_uri="", token_uri="", scopes={},
    client_id_setting="", client_secret_setting="",
    category="AI generation",
    summary="Generate Seedance 2.5 video (default or less-restriction) and Nano Banana Pro / GPT Image images through one task API.",
    base_url="https://api.piapi.ai",
    docs_url="https://piapi.ai/docs/overview",
    probe_path="/account/info",  # free; a bad key answers 401 {"message":"Failed to verify api key"}
)

TINYFISH = OAuthProvider(
    service="tinyfish",
    display_name="TinyFish",
    auth_kind="key",
    token_label="API key",
    token_placeholder="your TinyFish API key",
    token_header="X-API-Key",
    token_format="{secret}",
    setup_url="https://agent.tinyfish.ai/api-keys",
    setup_action_label="Get your TinyFish API key",
    setup_steps=(
        "Sign in to TinyFish and open API keys.",
        "Create or copy an API key and paste it here.",
    ),
    setup_note=(
        "Search and Fetch are free within TinyFish's published limits. Agent runs cost $0.016 "
        "per reported step; treg reads the terminal step count before settling a platform call."
    ),
    auth_uri="", token_uri="", scopes={},
    client_id_setting="", client_secret_setting="",
    category="SEO",
    summary="Search and fetch the web, or run an asynchronous browser agent toward a stated goal.",
    base_url="https://agent.tinyfish.ai",
    catalog_targets=(
        CatalogTarget(host="api.search.tinyfish.ai", base_url="https://api.search.tinyfish.ai"),
        CatalogTarget(host="api.fetch.tinyfish.ai", base_url="https://api.fetch.tinyfish.ai"),
    ),
    extra_tools=(
        {"suffix": "search", "base_url": "https://api.search.tinyfish.ai"},
        {"suffix": "fetch", "base_url": "https://api.fetch.tinyfish.ai"},
    ),
    docs_url="https://docs.tinyfish.ai/",
    probe_path="/v1/wallet",
)

TIKHUB = OAuthProvider(
    service="tikhub",
    display_name="TikHub",
    auth_kind="key",
    token_label="API key",
    token_placeholder="your TikHub API key",
    # token_header / token_format default to Authorization: Bearer {secret}
    setup_url="https://tikhub.io/users/api_keys",
    setup_action_label="Get your TikHub API key",
    setup_steps=(
        "Sign in to TikHub and open the API Keys page.",
        "Create a key and copy it.",
    ),
    setup_note="Data calls are billed per successful request; the account check is not.",
    auth_uri="", token_uri="",
    scopes={},
    client_id_setting="", client_secret_setting="",
    category="Social media",
    summary="Read TikTok, Instagram, YouTube, X and more social platforms through one unified API.",
    # The enterprise node serves the same API and keys; only there does an account's higher RPS
    # level take effect (api.tikhub.io caps every key lower).
    base_url="https://api-node-enterprise.tikhub.io",
    legacy_base_urls=("https://api.tikhub.io",),
    docs_url="https://docs.tikhub.io/",
    probe_path="/api/v1/tikhub/user/get_user_info",  # account info — the natural key check
)

GETXAPI = OAuthProvider(
    service="getxapi",
    display_name="GetXAPI",
    auth_kind="key",
    token_label="API key",
    token_placeholder="your GetXAPI API key",
    # token_header / token_format default to Authorization: Bearer {secret}
    setup_url="https://www.getxapi.com/signup",
    setup_action_label="Get your GetXAPI API key",
    setup_steps=(
        "Sign up at GetXAPI; a new account gets a small free credit.",
        "Open the dashboard, create an API key and copy it.",
    ),
    setup_note="Every data call is billed, a not-found included; the account check is free.",
    auth_uri="", token_uri="",
    scopes={},
    client_id_setting="", client_secret_setting="",
    category="Social media",
    summary=(
        "Read public X (Twitter) data: search posts and accounts, profiles, timelines, followers, "
        "replies, threads, articles, lists, communities, Spaces and trends."
    ),
    base_url="https://api.getxapi.com",
    docs_url="https://docs.getxapi.com",
    # Free: 200 with the account's balance for a good key; 401 {"error": "Invalid API key"} for a bad one.
    probe_path="/account/me",
)

BRIGHTDATA = OAuthProvider(
    service="brightdata",
    display_name="Bright Data",
    auth_kind="key",
    token_label="API token",
    token_placeholder="your Bright Data API token",
    # Authorization: Bearer {secret} (defaults)
    setup_url="https://brightdata.com/cp/setting/users",
    setup_action_label="Get your Bright Data API token",
    setup_steps=(
        "Sign in to Bright Data and open Account settings → API tokens.",
        "Create a token and copy it.",
    ),
    auth_uri="", token_uri="",
    scopes={},
    client_id_setting="", client_secret_setting="",
    category="Social media",
    summary="Scrape social platforms and the web through Bright Data's Web Scraper API.",
    # Several product APIs share one host and one Bearer scheme; the social entry is pinned to the
    # Web Scraper API (/datasets/v3/…).
    base_url="https://api.brightdata.com",
    docs_url="https://docs.brightdata.com/api-reference/authentication",
    # Account status: free, answers 200 for a valid token and 401 "Invalid credentials" for a bad one
    # (/datasets/v3/datasets is not a real route: it 404s "Cannot GET" even with a valid token).
    probe_path="/status",
)

SEMRUSH = OAuthProvider(
    service="semrush",
    display_name="Semrush",
    auth_kind="key",
    token_label="API key",
    token_placeholder="your Semrush API key",
    token_location="query",  # Semrush authenticates the classic API with ?key=…, not a header
    token_param="key",
    token_format="{secret}",
    setup_url="https://www.semrush.com/accounts/subscription-info/api-units/",
    setup_action_label="Get your Semrush API key",
    setup_steps=(
        "Sign in to Semrush and open Subscription info → API units.",
        "Copy your API key.",
    ),
    setup_note="Reports spend API units; the key check reads your unit balance for free.",
    auth_uri="", token_uri="",
    scopes={},
    client_id_setting="", client_secret_setting="",
    category="SEO",
    summary="Domain, keyword and backlink analytics across Semrush's SEO database.",
    base_url="https://api.semrush.com/",
    docs_url="https://developer.semrush.com/api/v3/analytics/basic-docs/",
    # The free unit-balance check lives on a DIFFERENT host than the data API, so verify against it
    # directly. No probe_path: the classic API is CSV-only with no free GET on api.semrush.com, so the
    # provisioned tool carries no ongoing health probe (one would spend API units on every run).
    probe_url="https://www.semrush.com/users/countapiunits.html",
)

CRUNCHBASE = OAuthProvider(
    service="crunchbase",
    display_name="Crunchbase",
    auth_kind="key",
    token_label="API key",
    token_placeholder="your Crunchbase user key",
    token_header="X-cb-user-key",
    token_format="{secret}",
    setup_url="https://data.crunchbase.com/docs/using-the-api",
    setup_action_label="Find your Crunchbase API key",
    setup_steps=(
        "Crunchbase issues API keys with an Enterprise/Applications license — a Team Owner finds it "
        "under Integrations settings.",
        "Paste it here.",
    ),
    setup_note="Requires a paid Crunchbase API license; keys are not self-service.",
    auth_uri="", token_uri="",
    scopes={},
    client_id_setting="", client_secret_setting="",
    category="Enrichment",
    summary="Company, funding, acquisition and people data from Crunchbase.",
    base_url="https://api.crunchbase.com/v4/data",
    docs_url="https://data.crunchbase.com/docs/using-the-api",
    probe_path="/autocompletes?query=google&limit=1",  # rate-limited, no per-call credit
)

JUSTONEAPI = OAuthProvider(
    service="justoneapi",
    display_name="Just One API",
    auth_kind="key",
    token_label="API token",
    token_placeholder="your Just One API token",
    token_location="query",  # token rides as ?token=…, not a header
    token_param="token",
    token_format="{secret}",
    setup_url="https://dashboard.justoneapi.com/en",
    setup_action_label="Get your Just One API token",
    setup_steps=(
        "Sign in to the Just One API dashboard and open Token management.",
        "Copy your token.",
    ),
    setup_note="Data calls are billed only on success (code 0); errors and empty results are free.",
    auth_uri="", token_uri="",
    scopes={},
    client_id_setting="", client_secret_setting="",
    category="Social media",
    summary="A second social-scraping backend — TikTok, Instagram, YouTube, X, Weibo, Xiaohongshu and more.",
    base_url="https://api.justoneapi.com",
    docs_url="https://docs.justoneapi.com/en/usage",
    # A bad token returns HTTP 401 {"code":100,"message":"TOKEN INVALID/UNACTIVATE"}, so
    # the standard status check rejects it. A valid token on this endpoint returns code:0 (~1 credit).
    # The param is camelCase `uniqueId`: snake_case `unique_id` answers HTTP 400 "must input one of
    # them (uniqueId or secUid)".
    probe_path="/api/tiktok/get-user-detail/v1?uniqueId=tiktok",
)

EVERYINFRA = OAuthProvider(
    service="everyinfra",
    display_name="EveryInfra",
    auth_kind="key",
    token_label="API key",
    token_placeholder="your EveryInfra API key",
    # token_header / token_format default to Authorization: Bearer {secret}
    setup_url="https://everyinfra.com/app#keys",
    setup_action_label="Get your EveryInfra API key",
    setup_steps=(
        "Sign in to EveryInfra and open API Keys in the console.",
        "Create a key and copy it.",
    ),
    setup_note="Data calls are billed per request; the account check is free.",
    auth_uri="", token_uri="",
    scopes={},
    client_id_setting="", client_secret_setting="",
    category="Social media",
    summary=(
        "Search and read Douyin, Xiaohongshu, Weibo and Bilibili posts, and Taobao, JD.com, 1688 "
        "and Xianyu products."
    ),
    base_url="https://api.everyinfra.com",
    docs_url="https://everyinfra.com/en/docs",
    probe_path="/api/v1/account",  # free; an invalid key gets a 401 here
)

SCRAPECREATORS = OAuthProvider(
    service="scrapecreators",
    display_name="ScrapeCreators",
    auth_kind="key",
    token_label="API key",
    token_placeholder="your ScrapeCreators API key",
    token_header="x-api-key",
    token_format="{secret}",
    setup_url="https://scrapecreators.com",
    setup_action_label="Get your ScrapeCreators API key",
    setup_steps=(
        "Sign up at scrapecreators.com and open the dashboard.",
        "Copy your API key.",
    ),
    setup_note="Data calls are billed per credit; the credit-balance check is free.",
    auth_uri="", token_uri="",
    scopes={},
    client_id_setting="", client_secret_setting="",
    category="Social media",
    summary="Scrape public profiles, posts and ads across TikTok, Instagram, YouTube, LinkedIn, Reddit and 15+ platforms.",
    base_url="https://api.scrapecreators.com",
    docs_url="https://docs.scrapecreators.com",
    # Free credit check. It answers HTTP 200 even for a BAD key ({"success":true,"creditCount":0}),
    # so validity is the creditCount field, not the status. A real key
    # with 0 credits also fails, which is right: such a key gets 402 on every data endpoint anyway.
    probe_path="/v1/account/credit-balance",
    token_verify_field="creditCount",
)


VIRLOAI = OAuthProvider(
    service="virloai",
    display_name="Virlo",
    auth_kind="key",
    token_label="API key",
    token_placeholder="virlo_tkn_...",
    # token_header / token_format default to Authorization: Bearer {secret}
    setup_url="https://virlo.ai",
    setup_action_label="Get your Virlo API key",
    setup_steps=(
        "Sign in to Virlo and open Settings, then API.",
        "Create a key and copy it.",
    ),
    setup_note=("Data calls spend credits; the balance check is free. Live platform reads cost "
                "one credit even when they return nothing."),
    auth_uri="", token_uri="",
    scopes={},
    client_id_setting="", client_secret_setting="",
    category="Social media",
    summary=("Find what is trending in short-form video on TikTok, Reels and Shorts (topics, "
             "formats, sounds, hooks and hashtags), search videos and creators, and read live "
             "videos, comments, transcripts and Meta ads."),
    base_url="https://api.virlo.ai/v1",
    docs_url="https://dev.virlo.ai/docs",
    # Free: 200 with the balance for a good key; 401 invalid_api_key or missing_api_key otherwise.
    probe_path="/account/balance",
)


UNLIMITEDSCRAPERS = OAuthProvider(
    service="unlimitedscrapers",
    display_name="Unlimited Scrapers",
    auth_kind="key",
    token_label="API key",
    token_placeholder="usk_...",
    token_header="x-api-key",
    token_format="{secret}",
    setup_url="https://unlimitedscrapers.com/login?next=/dashboard/keys",
    setup_action_label="Get your Unlimited Scrapers API key",
    setup_steps=(
        "Sign in to unlimitedscrapers.com by email and open Dashboard, then Keys.",
        "Create a key and copy it.",
    ),
    setup_note=("Calls are paid from a prepaid USD wallet; the key check is free. A missing, private "
                "or empty target is charged like any other answer."),
    auth_uri="", token_uri="",
    scopes={},
    client_id_setting="", client_secret_setting="",
    category="Social media",
    summary=("Read public TikTok data: profiles, videos, followers, comments and replies, sounds, "
             "hashtags, and video, user, hashtag and keyword search."),
    base_url="https://api.unlimitedscrapers.com/v1",
    docs_url="https://unlimitedscrapers.com/docs",
    # Free, even at a zero balance: 200 with the wallet balance for a good key; 401 invalid_api_key otherwise.
    probe_path="/usage?days=1",
)


DATAFORSEO = OAuthProvider(
    service="dataforseo",
    display_name="DataForSEO",
    auth_kind="key",
    token_label="API login:password",
    token_placeholder="your DataForSEO login:password",
    token_header="Authorization",
    token_format="Basic {secret}",
    token_encode="base64",  # paste "login:password"; we Base64 it for HTTP Basic
    setup_url="https://app.dataforseo.com/api-access",
    setup_action_label="Get your DataForSEO API credentials",
    setup_steps=(
        "Sign in to DataForSEO and open API access.",
        "Copy your API login and the SEPARATE API password (not your account password).",
        "Paste them here as login:password.",
    ),
    setup_note="Use the API password from the dashboard, not your account login password.",
    auth_uri="", token_uri="",
    scopes={},
    client_id_setting="", client_secret_setting="",
    category="SEO",
    summary="SERP, keyword, backlink, on-page and traffic data across search engines.",
    base_url="https://api.dataforseo.com/v3",
    docs_url="https://docs.dataforseo.com/v3/auth/",
    probe_path="/appendix/user_data",  # free account info (no credits)
)

SERANKING = OAuthProvider(
    service="seranking",
    display_name="SE Ranking",
    auth_kind="key",
    token_label="API key",
    token_placeholder="your SE Ranking API key",
    token_header="Authorization",
    token_format="Token {secret}",  # the word "Token", not "Bearer"
    setup_url="https://seranking.com/api/how-to-get-api/",
    setup_action_label="Get your SE Ranking API key",
    setup_steps=(
        "Sign in to SE Ranking and open the API section.",
        "Create an API key and copy it.",
    ),
    auth_uri="", token_uri="",
    scopes={},
    client_id_setting="", client_secret_setting="",
    category="SEO",
    summary="Rank tracking, keyword research, backlinks and competitor data.",
    base_url="https://api.seranking.com",
    docs_url="https://seranking.com/api/data/getting-started/",
    probe_path="/v1/account/subscription",  # free key check + plan
)

MOZ = OAuthProvider(
    service="moz",
    display_name="Moz",
    auth_kind="key",
    token_label="AccessID:SecretKey",
    token_placeholder="your Moz AccessID:SecretKey",
    token_header="Authorization",
    token_format="Basic {secret}",
    token_encode="base64",  # paste "AccessID:SecretKey"; Base64 for HTTP Basic
    setup_url="https://moz.com/api/dashboard",
    setup_action_label="Get your Moz API credentials",
    setup_steps=(
        "Open the Moz API dashboard.",
        "Copy your Access ID and Secret Key.",
        "Paste them here as AccessID:SecretKey.",
    ),
    auth_uri="", token_uri="",
    scopes={},
    client_id_setting="", client_secret_setting="",
    category="SEO",
    summary="Domain Authority, Page Authority, backlinks and link metrics.",
    base_url="https://lsapi.seomoz.com/v2",
    docs_url="https://moz.com/api/docs",
    # POST /usage_data {} is Moz's quota meter: free, and it answers 200 even when the account's row
    # quota is exhausted — so it probes key VALIDITY without ever spending or false-alarming on an
    # empty quota. (/quota is not a real V2 route: the API's own error
    # message enumerates the valid actions and /quota is absent — see src/treg/catalog/moz.yaml.)
    probe_method="POST",
    probe_path="/usage_data",
    probe_json={},
)

MAJESTIC = OAuthProvider(
    service="majestic",
    display_name="Majestic",
    auth_kind="key",
    token_label="OpenApp API key",
    token_placeholder="your Majestic app_api_key",
    token_location="query",
    token_param="app_api_key",
    token_format="{secret}",
    setup_url="https://developer-support.majestic.com/openapps/",
    setup_action_label="Get your Majestic OpenApp key",
    setup_steps=(
        "Register an OpenApp in Majestic developer settings.",
        "Copy the app_api_key.",
    ),
    setup_note="Requires a paid Majestic plan and a registered OpenApp.",
    auth_uri="", token_uri="",
    scopes={},
    client_id_setting="", client_secret_setting="",
    category="SEO",
    summary="Backlink metrics — Trust Flow, Citation Flow, referring domains and anchors.",
    base_url="https://api.majestic.com",
    docs_url="https://developer-support.majestic.com/api/",
    probe_path="/api/json?cmd=GetSubscriptionInfo",  # free (0 Analysis Units)
    # Answers HTTP 200 even on a bad key; validity is {"Code":"OK"} vs {"Code":"FailedRequestViaAPI"}.
    token_ok_field="Code",
    token_ok_value="OK",
)

SERPSTAT = OAuthProvider(
    service="serpstat",
    display_name="Serpstat",
    auth_kind="key",
    token_label="API token",
    token_placeholder="your Serpstat token",
    token_location="query",
    token_param="token",
    token_format="{secret}",
    setup_url="https://serpstat.com/api/660-how-to-get-create-token/",
    setup_action_label="Get your Serpstat API token",
    setup_steps=(
        "Sign in to Serpstat and open the API page.",
        "Create a token and copy it.",
    ),
    auth_uri="", token_uri="",
    scopes={},
    client_id_setting="", client_secret_setting="",
    category="SEO",
    summary="Keyword research, backlinks, rank tracking and domain analytics.",
    base_url="https://api.serpstat.com/v4",
    docs_url="https://api-docs.serpstat.com/",
    # JSON-RPC over POST; a bad token answers HTTP 200 with an `error` object, so reject on that field.
    probe_method="POST",
    probe_json={"id": "1", "method": "SerpstatLimitsProcedure.getStats", "params": {}},
    token_reject_field="error",
)


LUSHA = OAuthProvider(
    service="lusha",
    display_name="Lusha",
    auth_kind="key",
    token_label="API key",
    token_placeholder="your Lusha API key",
    token_header="api_key",  # literally "api_key", no scheme prefix
    token_format="{secret}",
    setup_url="https://dashboard.lusha.com/api",
    setup_action_label="Get your Lusha API key",
    setup_steps=("Sign in to Lusha and open the API settings.", "Copy your API key."),
    setup_note="API access is generally on paid plans (Pro/Scale).",
    auth_uri="", token_uri="",
    scopes={},
    client_id_setting="", client_secret_setting="",
    category="Enrichment",
    summary="Verified direct-dial and mobile phone numbers, plus person and company enrichment.",
    base_url="https://api.lusha.com",
    docs_url="https://docs.lusha.com/apis/openapi/section/authentication",
    probe_path="/v3/account/usage",  # free account snapshot
)

CORESIGNAL = OAuthProvider(
    service="coresignal",
    display_name="Coresignal",
    auth_kind="key",
    token_label="API key",
    token_placeholder="your Coresignal API key",
    token_header="apikey",  # one word, lowercase
    token_format="{secret}",
    setup_url="https://dashboard.coresignal.com/",
    setup_action_label="Get your Coresignal API key",
    setup_steps=("Sign in to the Coresignal dashboard and open API keys.", "Copy your key."),
    auth_uri="", token_uri="",
    scopes={},
    client_id_setting="", client_secret_setting="",
    category="Enrichment",
    summary="Large-scale employee, job-posting and company data via search and collect.",
    base_url="https://api.coresignal.com/cdapi/v2",
    docs_url="https://docs.coresignal.com/api-introduction/authorization",
    # No free account endpoint: POST an empty body — a valid key answers 400 (no charge), an invalid
    # key answers 401 — so only 401/403 count as a bad-key rejection (verified: bad key -> 401).
    probe_method="POST",
    probe_path="/company_base/search/es_dsl",
    probe_json={},
    probe_reject_statuses=(401, 403),
)

DIFFBOT = OAuthProvider(
    service="diffbot",
    display_name="Diffbot",
    auth_kind="key",
    token_label="API token",
    token_placeholder="your Diffbot token",
    token_location="query",  # normal Diffbot calls use ?token=; Web Search overrides this below
    token_param="token",
    token_format="{secret}",
    setup_url="https://app.diffbot.com/get-started/",
    setup_action_label="Get your Diffbot token",
    setup_steps=("Sign in to Diffbot and open your account.", "Copy your API token."),
    auth_uri="", token_uri="",
    scopes={},
    client_id_setting="", client_secret_setting="",
    category="Enrichment",
    summary="Knowledge-graph entities (organizations, people) and AI web extraction.",
    # Enhance/enrich + DQL live on the KG host; the free account probe lives on the api host, so verify
    # off-host. The provisioned tool points at the KG host (the enrichment value).
    base_url="https://kg.diffbot.com/kg/v3",
    catalog_targets=(
        CatalogTarget(host="api.diffbot.com", base_url="https://api.diffbot.com"),
        CatalogTarget(
            host="llm.diffbot.com", base_url="https://llm.diffbot.com",
            token_location="header", token_header="Authorization", token_format="Bearer {secret}",
        ),
        CatalogTarget(host="nl.diffbot.com", base_url="https://nl.diffbot.com"),
    ),
    docs_url="https://docs.diffbot.com/reference/authentication",
    probe_url="https://api.diffbot.com/v4/account",  # token injected as ?token=…
)

THECOMPANIESAPI = OAuthProvider(
    service="thecompaniesapi",
    display_name="The Companies API",
    auth_kind="key",
    token_label="API token",
    token_placeholder="your Companies API token",
    token_header="Authorization",
    token_format="Basic {secret}",  # the RAW token after "Basic ", NOT base64 (no token_encode)
    setup_url="https://www.thecompaniesapi.com/",
    setup_action_label="Get your Companies API token",
    setup_steps=("Sign up at thecompaniesapi.com.", "Copy your API token from the dashboard."),
    auth_uri="", token_uri="",
    scopes={},
    client_id_setting="", client_secret_setting="",
    category="Enrichment",
    summary="Firmographics and technology-stack detection across ~50M companies.",
    base_url="https://api.thecompaniesapi.com/v2",
    docs_url="https://www.thecompaniesapi.com/api/authentication",
    probe_path="/companies?simplified=true&size=1",  # free (no credits), auth required
)

LEADMAGIC = OAuthProvider(
    service="leadmagic",
    display_name="LeadMagic",
    auth_kind="key",
    token_label="API key",
    token_placeholder="your LeadMagic API key",
    token_header="X-API-Key",
    token_format="{secret}",
    setup_url="https://app.leadmagic.io/dashboard/api-keys",
    setup_action_label="Get your LeadMagic API key",
    setup_steps=("Sign in to LeadMagic and open API keys.", "Copy your key."),
    auth_uri="", token_uri="",
    scopes={},
    client_id_setting="", client_secret_setting="",
    category="Enrichment",
    summary="Find and verify emails and mobile numbers, and enrich people and companies.",
    base_url="https://api.leadmagic.io",
    docs_url="https://leadmagic.io/docs/v1/authentication",
    probe_path="/v1/credits",  # free — no credits consumed
)

ENRICHLAYER = OAuthProvider(
    service="enrichlayer", display_name="Enrichlayer", auth_kind="key",
    token_label="API key", token_placeholder="your Enrichlayer API key",
    token_header="Authorization", token_format="Bearer {secret}",
    setup_url="https://enrichlayer.com/", setup_action_label="Get your Enrichlayer API key",
    setup_steps=("Sign in to Enrichlayer and copy your API key.",),
    auth_uri="", token_uri="", scopes={}, client_id_setting="", client_secret_setting="",
    category="Enrichment",
    summary="Search and enrich people and companies; resolve profiles, contact data and jobs.",
    base_url="https://enrichlayer.com", docs_url="https://enrichlayer.com/docs",
    probe_path="/api/v2/credit-balance",
)


FIBER_AI = OAuthProvider(
    service="fiber-ai",
    display_name="Fiber AI",
    auth_kind="key",
    token_label="API key",
    token_placeholder="your Fiber API key (sk_live_...)",
    # Fiber also accepts apiKey in the JSON body / query string, and Authorization: Bearer.
    # Use the header so the key never lands in a logged URL.
    token_header="x-api-key",
    token_format="{secret}",
    setup_url="https://fiber.ai/app/api",
    setup_action_label="Get your Fiber AI API key",
    setup_steps=(
        "Sign in to Fiber AI and open the API keys page.",
        "Create a key and copy it (sk_live_… or sk_test_…).",
    ),
    setup_note="Fiber charges credits per successful reveal/enrich/search; the credit balance check is free. 7-day free trial available on self-serve plans.",
    auth_uri="", token_uri="",
    scopes={},
    client_id_setting="", client_secret_setting="",
    category="Enrichment",
    summary="Agent-native B2B data: search, enrich, reveal work emails/phones, and run live LinkedIn fetch on standard keys.",
    base_url="https://api.fiber.ai",
    docs_url="https://api.fiber.ai/docs",
    probe_path="/v1/get-org-credits",  # free; a bogus key answers 403 {"message":"Forbidden"}
)


CRUSTDATA = OAuthProvider(
    service="crustdata",
    display_name="Crustdata",
    auth_kind="key",
    token_label="API key",
    token_placeholder="your Crustdata API key",
    required_headers=(("x-api-version", "2025-11-01"),),
    setup_url="https://app.crustdata.com/team",
    setup_action_label="Get your Crustdata API key",
    setup_steps=(
        "Sign in to Crustdata and open your team.",
        "Open API Keys, create a key, and copy it.",
    ),
    setup_note=(
        "Search and enrichment spend credits from your Crustdata account; permissions and the "
        "credit-balance check are free."
    ),
    auth_uri="", token_uri="",
    scopes={},
    client_id_setting="", client_secret_setting="",
    category="Enrichment",
    summary=(
        "Search and enrich companies, people and jobs, resolve identities, and retrieve live web data."
    ),
    base_url="https://api.crustdata.com",
    docs_url="https://docs.crustdata.com",
    probe_path="/account/credits",
)

THEIRSTACK = OAuthProvider(
    service="theirstack", display_name="TheirStack", auth_kind="key",
    token_label="API key", token_placeholder="your TheirStack API key",
    setup_url="https://app.theirstack.com/",
    setup_action_label="Get your TheirStack API key",
    setup_steps=("Sign in to TheirStack and open your workspace settings.",
                 "Create or copy an API key and paste it here."),
    setup_note="Jobs and company data spend API credits. The balance check is free.",
    auth_uri="", token_uri="", scopes={}, client_id_setting="", client_secret_setting="",
    category="Enrichment",
    summary="Search jobs and companies, inspect technologies and buying intent, and browse filter catalogs.",
    base_url="https://api.theirstack.com",
    docs_url="https://theirstack.com/en/docs/what-is-theirstack",
    probe_path="/v0/billing/credit-balance",
)


JOBSPIPE = OAuthProvider(
    service="jobspipe", display_name="JobsPipe", auth_kind="key",
    token_label="API key", token_placeholder="your JobsPipe API key (jp_live_…)",
    token_header="Authorization", token_format="Bearer {secret}",
    setup_url="https://jobspipe.dev/signup",
    setup_action_label="Get your JobsPipe API key",
    setup_steps=("Sign up at JobsPipe (new accounts get 1,000 free credits, once).",
                 "Open the dashboard, create an API key and copy it."),
    setup_note="Each job costs a credit the first time your account pulls it in a month; repeats, empty pages, counts and company suggestions are free.",
    auth_uri="", token_uri="", scopes={}, client_id_setting="", client_secret_setting="",
    category="Jobs data",
    summary="Search job postings with full descriptions and pay, poll for new ones, benchmark salaries by country and read company technologies.",
    base_url="https://api.jobspipe.dev",
    docs_url="https://jobspipe.dev/docs",
    probe_path="/v1/account",  # free; a bad key gets 401
)


AVIATO = OAuthProvider(
    service="aviato",
    display_name="Aviato",
    auth_kind="key",
    token_label="API key",
    token_placeholder="your Aviato API key",
    setup_url="https://data.aviato.co/",
    setup_action_label="Get your Aviato API key",
    setup_steps=(
        "Sign in to Aviato Data and open Teams.",
        "Select your team, open API Keys, create a key, and copy it.",
    ),
    setup_note="Search, enrichment and contact-data calls spend credits from your Aviato team balance.",
    auth_uri="", token_uri="",
    scopes={},
    client_id_setting="", client_secret_setting="",
    category="Enrichment",
    summary=(
        "Search and enrich people and companies, including employees, founders, funding, "
        "investments and contact data."
    ),
    base_url="https://data.api.aviato.co",
    docs_url="https://docs.data.aviato.co",
    probe_path="/billing/balance",
)

EXA = OAuthProvider(
    service="exa",
    display_name="Exa",
    auth_kind="key",
    token_label="API key",
    token_placeholder="your Exa API key",
    # Exa takes the key as an x-api-key header (or Authorization: Bearer). Header, so the key never
    # lands in a logged URL.
    token_header="x-api-key",
    token_format="{secret}",
    setup_url="https://dashboard.exa.ai/api-keys",
    setup_action_label="Get your Exa API key",
    setup_steps=(
        "Sign in to the Exa dashboard and open API Keys.",
        "Create a key and copy it.",
    ),
    setup_note=(
        "Every call is metered in dollars from your Exa balance (search $7/1k, page contents $1/1k, "
        "answer $5/1k). Connecting spends one cached contents call, $0.001."
    ),
    auth_uri="", token_uri="",
    scopes={},
    client_id_setting="", client_secret_setting="",
    category="SEO",
    summary=(
        "Semantic web search, people/company/news/publication search, page contents, similar links "
        "and cited answers over Exa's own web index."
    ),
    base_url="https://api.exa.ai",
    docs_url="https://docs.exa.ai/reference/getting-started",
    # Exa has no free account route (/v0/teams/me answers 404 on every key). The cheapest
    # authenticated call is /contents on a cached public page: $0.001, 401 INVALID_API_KEY on a bad key.
    probe_path="/contents",
    probe_method="POST",
    probe_json={"urls": ["https://example.com"], "text": {"maxCharacters": 1}},
)

SEARCH1API = OAuthProvider(
    service="search1api",
    display_name="Search1API",
    auth_kind="key",
    token_label="API key",
    token_placeholder="your Search1API key",
    setup_url="https://app.s1.dev/",
    setup_action_label="Get your Search1API key",
    setup_steps=("Sign in and open API Keys.", "Create or copy an API key."),
    setup_note="Calls spend Search1API credits. treg checks the free Usage endpoint when connecting.",
    auth_uri="", token_uri="", scopes={},
    client_id_setting="", client_secret_setting="",
    category="SEO",
    summary="Search the web and news, read pages, discover sites, and extract content.",
    base_url="https://api.search1api.com",
    docs_url="https://s1.dev/docs",
    probe_path="/usage",
)

TAVILY = OAuthProvider(
    service="tavily",
    display_name="Tavily",
    auth_kind="key",
    token_label="API key",
    token_placeholder="tvly-…",
    setup_url="https://app.tavily.com/home",
    setup_action_label="Get your Tavily API key",
    setup_steps=(
        "Sign in to Tavily and open the API Keys section.",
        "Create or copy a key.",
    ),
    setup_note=(
        "Search, Extract, Map and Crawl spend Tavily API credits. treg checks the free Usage "
        "endpoint when you connect the key."
    ),
    auth_uri="", token_uri="",
    scopes={},
    client_id_setting="", client_secret_setting="",
    category="SEO",
    summary="Search the open web, extract pages, map sites and crawl page content.",
    base_url="https://api.tavily.com",
    docs_url="https://docs.tavily.com/documentation/api-reference",
    probe_path="/usage",
)

OCTEN = OAuthProvider(
    service="octen",
    display_name="Octen",
    auth_kind="key",
    token_label="API key",
    token_placeholder="your Octen API key",
    token_header="x-api-key",
    token_format="{secret}",
    setup_url="https://octen.ai/platform",
    setup_action_label="Get your Octen API key",
    setup_steps=(
        "Sign in to the Octen API Platform and create or copy an API key.",
        "Paste the key here.",
    ),
    setup_note="Search and extraction calls spend your Octen pay-as-you-go balance.",
    auth_uri="", token_uri="",
    scopes={},
    client_id_setting="", client_secret_setting="",
    category="SEO",
    summary="Search the web and news, run broad searches, and extract page content.",
    base_url="https://api.octen.ai",
    docs_url="https://docs.octen.ai/",
    probe_path="/search",
    probe_method="POST",
    probe_json={"query": ""},
    probe_reject_statuses=(401, 403),
    probe_deferred_statuses=(400,),
)

PARALLEL = OAuthProvider(
    service="parallel",
    display_name="Parallel",
    auth_kind="key",
    token_label="API key",
    token_placeholder="your Parallel API key",
    token_header="x-api-key",
    token_format="{secret}",
    setup_url="https://platform.parallel.ai",
    setup_action_label="Get your Parallel API key",
    setup_steps=(
        "Sign in to the Parallel Platform and open API Keys.",
        "Create or copy a key.",
    ),
    setup_note=(
        "Every search, extract and research call spends your Parallel balance. Connecting reads "
        "the free monitor count, which spends nothing."
    ),
    auth_uri="", token_uri="",
    scopes={},
    client_id_setting="", client_secret_setting="",
    category="SEO",
    summary="Search the web, images, places, products, flights and hotels, extract pages, find "
            "people or companies, and run cited web research.",
    base_url="https://api.parallel.ai",
    docs_url="https://docs.parallel.ai/getting-started/overview",
    # Free read: a bogus key answers 401 {"code":16,"message":"Invalid API key (C.1)"}.
    probe_path="/v1/monitors/stats",
)

LINKUP = OAuthProvider(
    service="linkup",
    display_name="Linkup",
    auth_kind="key",
    token_label="API key",
    token_placeholder="your Linkup API key",
    setup_url="https://app.linkup.so",
    setup_action_label="Get your Linkup API key",
    setup_steps=(
        "Sign in to Linkup and open the API Keys section.",
        "Create or copy a key.",
    ),
    setup_note=(
        "Search, Fetch and Research use prepaid USD credit. treg checks the free balance "
        "endpoint when you connect the key."
    ),
    auth_uri="", token_uri="",
    scopes={},
    client_id_setting="", client_secret_setting="",
    category="SEO",
    summary="Search the web, fetch pages, and run sourced research.",
    base_url="https://api.linkup.so",
    docs_url="https://docs.linkup.so/pages/documentation/get-started/introduction",
    probe_path="/v1/credits/balance",
)

YOU = OAuthProvider(
    service="you",
    display_name="You.com",
    auth_kind="key",
    token_label="API key",
    token_placeholder="your You.com API key",
    token_header="X-API-Key",
    token_format="{secret}",
    setup_url="https://you.com/platform",
    setup_action_label="Get your You.com API key",
    setup_steps=(
        "Sign in to You.com Platform and create an API key.",
        "Copy the key and connect it here.",
    ),
    setup_note="Search, Contents, Answer and Research use prepaid USD credit. treg checks the account balance when you connect the key.",
    auth_uri="", token_uri="",
    scopes={},
    client_id_setting="", client_secret_setting="",
    category="SEO",
    summary="Search the web, extract pages, and get cited answers or research.",
    base_url="https://api.you.com",
    catalog_targets=(CatalogTarget(host="ydc-index.io", base_url="https://ydc-index.io"),),
    docs_url="https://you.com/docs/welcome",
    probe_path="/v1/billing/account_balance",
)

VALYU = OAuthProvider(
    service="valyu",
    display_name="Valyu",
    auth_kind="key",
    token_label="API key",
    token_placeholder="your Valyu API key",
    token_header="X-API-Key",
    token_format="{secret}",
    setup_url="https://platform.valyu.ai",
    setup_action_label="Get your Valyu API key",
    setup_steps=("Sign in to Valyu Platform and open API Keys.", "Create or copy a key."),
    setup_note="Search, Contents, Answer and DeepResearch use Valyu credits. Datasource discovery checks the key without a paid query.",
    auth_uri="", token_uri="", scopes={},
    client_id_setting="", client_secret_setting="",
    category="Research & public data",
    summary="Search the web and specialist sources, extract pages, and run cited research.",
    base_url="https://api.valyu.ai",
    docs_url="https://docs.valyu.ai/home",
    probe_path="/v1/datasources",
)

SERPER = OAuthProvider(
    service="serper",
    display_name="Serper",
    auth_kind="key",
    token_label="API key",
    token_placeholder="your Serper API key",
    token_header="X-API-KEY",
    token_format="{secret}",
    setup_url="https://serper.dev/api-keys",
    setup_action_label="Get your Serper API key",
    setup_steps=(
        "Sign in to Serper and open API keys.",
        "Create or copy an API key and paste it here.",
    ),
    setup_note=(
        "Search calls spend Serper credits. treg checks the free Account endpoint when you "
        "connect the key; the separate Webpage tool uses the same key on Serper's scrape host."
    ),
    auth_uri="", token_uri="", scopes={},
    client_id_setting="", client_secret_setting="",
    category="SEO",
    summary="Search Google result verticals and extract a web page as text or Markdown.",
    base_url="https://google.serper.dev",
    catalog_targets=(
        CatalogTarget(host="scrape.serper.dev", base_url="https://scrape.serper.dev"),
    ),
    extra_tools=(
        {"suffix": "scrape", "base_url": "https://scrape.serper.dev"},
    ),
    docs_url="https://serper.dev/playground",
    probe_path="/account",
)

SEARCHAPI = OAuthProvider(
    service="searchapi",
    display_name="SearchApi",
    auth_kind="key",
    token_label="API key",
    token_placeholder="your SearchApi API key",
    token_header="Authorization",
    token_format="Bearer {secret}",
    setup_url="https://www.searchapi.io/api_tokens",
    setup_action_label="Get your SearchApi API key",
    setup_steps=(
        "Sign up or sign in at SearchApi and open API Keys.",
        "Copy your API key and paste it here.",
    ),
    setup_note=(
        "Every engine bills one search per call, including a search that finds no results; "
        "requests that fail are free. treg checks the free account endpoint when you connect "
        "the key."
    ),
    auth_uri="", token_uri="", scopes={},
    client_id_setting="", client_secret_setting="",
    category="SEO",
    summary="Search Google, Bing, YouTube, Amazon and other engines and marketplaces in real "
            "time, as structured JSON.",
    base_url="https://www.searchapi.io/api/v1",
    docs_url="https://www.searchapi.io/docs/google",
    probe_path="/me",  # free account usage; 401 on a bad key
)

BRAVESEARCH = OAuthProvider(
    service="bravesearch", display_name="Brave Search", auth_kind="key",
    token_label="Search API key", token_placeholder="your Brave Search API key",
    token_header="X-Subscription-Token", token_format="{secret}",
    setup_url="https://api-dashboard.search.brave.com/app/keys",
    setup_action_label="Get your Brave Search API key",
    setup_steps=("Activate the Search plan in Brave's API dashboard.",
                 "Create a Search API key and paste it here."),
    setup_note="Brave has no key-readable balance endpoint. Connecting checks the key with one paid web search.",
    auth_uri="", token_uri="", scopes={}, client_id_setting="", client_secret_setting="",
    category="Research & public data",
    summary="Search Brave's web, news, images, videos and places, and retrieve LLM context.",
    base_url="https://api.search.brave.com/res",
    docs_url="https://api-dashboard.search.brave.com/documentation",
    probe_path="/v1/web/search?q=example.com&count=1",
)

LOCALFALCON = OAuthProvider(
    service="localfalcon", display_name="Local Falcon", auth_kind="key",
    token_label="API key", token_placeholder="your Local Falcon API key",
    token_header="Authorization", token_format="Bearer {secret}",
    setup_url="https://www.localfalcon.com/api/credentials/",
    setup_action_label="Get your Local Falcon API key",
    setup_steps=("Enable On-Demand API access on your Local Falcon account.",
                 "Copy your API key from the API Credentials page and paste it here."),
    setup_note="Connecting checks the key with the free grid-points endpoint.",
    auth_uri="", token_uri="", scopes={}, client_id_setting="", client_secret_setting="",
    category="SEO",
    summary="Check where a business ranks in Google Maps across a grid of points, and search Maps by keyword.",
    base_url="https://api.localfalcon.com",
    docs_url="https://docs.localfalcon.com/",
    probe_path="/v1/grid/?lat=40.7484&lng=-73.9857&grid_size=3&radius=1&measurement=mi",
)

LITESCRAPE = OAuthProvider(
    service="litescrape",
    display_name="Litescrape",
    auth_kind="key",
    token_label="API key",
    token_placeholder="ls_live_…",
    setup_url="https://litescrape.com/",
    setup_action_label="Get your Litescrape API key",
    setup_steps=(
        "Open Litescrape and copy your API key.",
        "Paste the key here; treg checks the free key status endpoint.",
    ),
    setup_note="Search, places, reviews, app store and web tools use one prepaid call per successful response.",
    auth_uri="", token_uri="", scopes={},
    client_id_setting="", client_secret_setting="",
    category="SEO",
    summary="Search engines, maps, reviews, app stores, web pages and screenshots.",
    base_url="https://api.litescrape.com",
    docs_url="https://litescrape.com/docs/reference",
    probe_path="/api/keys/status",
    token_ok_field="status",
    token_ok_value="active",
)

KEENABLE = OAuthProvider(
    service="keenable",
    display_name="Keenable",
    auth_kind="key",
    token_label="API key",
    token_placeholder="keen_…",
    token_header="X-API-Key",
    token_format="{secret}",
    setup_url="https://app.keenable.ai/console",
    setup_action_label="Get your Keenable API key",
    setup_steps=(
        "Sign in to Keenable and open the console.",
        "Create or copy an API key.",
    ),
    setup_note=(
        "Search and Fetch each spend one request from the Keenable organization. Connecting checks "
        "the key with one $0.004 fetch because Keenable exposes no free authenticated account route."
    ),
    auth_uri="", token_uri="",
    scopes={},
    client_id_setting="", client_secret_setting="",
    category="SEO",
    summary="Search the web and fetch indexed or live pages as clean Markdown.",
    base_url="https://api.keenable.ai",
    docs_url="https://docs.keenable.ai/api-reference",
    probe_path="/v1/fetch?url=https%3A%2F%2Fdocs.keenable.ai%2F&max_chars=1",
    token_verify_field="url",
    probe_cost_micro=4_000,
)

OLOSTEP = OAuthProvider(
    service="olostep",
    display_name="Olostep",
    auth_kind="key",
    token_label="API key",
    token_placeholder="sk_…",
    setup_url="https://www.olostep.com/dashboard/api-keys",
    setup_action_label="Get your Olostep API key",
    setup_steps=(
        "Sign in to Olostep and open API Keys.",
        "Create or copy an API key.",
    ),
    setup_note=(
        "Olostep meters tools in credits: standard Scrape and bounded Map cost one credit, "
        "Search costs five, Answer costs twenty, and Crawl costs one per completed page. "
        "Connecting checks the free credit-balance endpoint."
    ),
    auth_uri="", token_uri="",
    scopes={},
    client_id_setting="", client_secret_setting="",
    category="SEO",
    summary="Scrape pages, search the web, answer questions, map sites and run bounded crawls.",
    base_url="https://api.olostep.com",
    docs_url="https://docs.olostep.com/",
    probe_path="/user/credits/info",
)

FIRECRAWL = OAuthProvider(
    service="firecrawl",
    display_name="Firecrawl",
    auth_kind="key",
    token_label="API key",
    token_placeholder="fc-…",
    setup_url="https://www.firecrawl.dev/app/api-keys",
    setup_action_label="Get your Firecrawl API key",
    setup_steps=(
        "Sign in to Firecrawl and open API Keys.",
        "Create or copy an API key.",
    ),
    setup_note=(
        "Scrape, Search, Map, Crawl and Batch Scrape spend Firecrawl credits. "
        "Connecting checks the free credit-usage endpoint."
    ),
    auth_uri="", token_uri="",
    scopes={},
    client_id_setting="", client_secret_setting="",
    category="SEO",
    summary="Scrape pages, search the web, map sites, and run bounded crawls or batches.",
    base_url="https://api.firecrawl.dev",
    docs_url="https://docs.firecrawl.dev/introduction",
    probe_path="/v2/team/credit-usage",
)

CRAWL4AI = OAuthProvider(
    service="crawl4ai",
    display_name="Crawl4AI",
    auth_kind="key",
    token_label="API key",
    token_placeholder="sk_live_…",
    # Bearer, not the also-accepted `x-api-key`, matching every Crawl4AI doc example. A bogus or
    # missing key answers 401 {"error": "sign in"} on the probe.
    token_header="Authorization",
    token_format="Bearer {secret}",
    setup_url="https://api.crawl4ai.com/dashboard/",
    setup_action_label="Get your Crawl4AI API key",
    setup_steps=(
        "Open the Crawl4AI dashboard and click Get a key (a 7-day pass key is issued at once).",
        "Verify your email for a permanent key and the signup credit, then copy it.",
    ),
    setup_note=(
        "Scrape, search, extract, answer, batch, jobs and recipes spend Crawl4AI credits "
        "(1 credit = $0.001; a page already in its archive costs half). "
        "Connecting checks the free balance endpoint."
    ),
    auth_uri="", token_uri="",
    scopes={},
    client_id_setting="", client_secret_setting="",
    category="SEO",
    summary="Scrape any page to clean Markdown, search the web, and extract typed JSON from pages.",
    base_url="https://api.crawl4ai.com",
    docs_url="https://api.crawl4ai.com/docs",
    probe_path="/v1/billing/balance",  # free: reads the credit balance, spends nothing
    catalog_targets=(
        # Lead (company and people search) answers from its own gate; the same key, same Bearer header.
        CatalogTarget(host="gate.crawl4ai.com", base_url="https://gate.crawl4ai.com"),
    ),
)

SPIDERCLOUD = OAuthProvider(
    service="spidercloud",
    display_name="Spider",
    auth_kind="key",
    token_label="API key",
    token_placeholder="sk-…",
    setup_url="https://spider.cloud/account/keys/",
    setup_action_label="Get your Spider API key",
    setup_steps=(
        "Sign in to Spider and open API Keys.",
        "Create or copy an API key.",
    ),
    setup_note=(
        "Spider bills pay-as-you-go usage from your dollar balance. treg checks the free "
        "balance endpoint when you connect the key."
    ),
    auth_uri="", token_uri="", scopes={},
    client_id_setting="", client_secret_setting="",
    category="SEO",
    summary="Scrape and crawl pages, search, discover links, unblock pages, and capture screenshots.",
    base_url="https://api.spider.cloud",
    docs_url="https://spider.cloud/docs/api/",
    probe_path="/data/credits",
)

PERPLEXITY = OAuthProvider(
    service="perplexity",
    display_name="Perplexity",
    auth_kind="key",
    token_label="API key",
    token_placeholder="pplx-…",
    setup_url="https://console.perplexity.ai/",
    setup_action_label="Get your Perplexity API key",
    setup_steps=(
        "Sign in to the Perplexity API console and open API keys.",
        "Generate or copy an API key.",
    ),
    setup_note=(
        "Search and Agent calls spend prepaid API credits. The credit balance is shown in the "
        "console; connecting checks the free Agent model-list endpoint."
    ),
    auth_uri="", token_uri="", scopes={},
    client_id_setting="", client_secret_setting="",
    category="SEO",
    summary="Search the web and get cited answers or background research.",
    base_url="https://api.perplexity.ai",
    docs_url="https://docs.perplexity.ai/docs/getting-started/overview",
    probe_path="/v1/models",
)

SCRAPEGRAPHAI = OAuthProvider(
    service="scrapegraphai",
    display_name="ScrapeGraphAI",
    auth_kind="key",
    token_label="API key",
    token_placeholder="sgai-…",
    token_header="SGAI-APIKEY",
    token_format="{secret}",
    setup_url="https://scrapegraphai.com/dashboard",
    setup_action_label="Get your ScrapeGraphAI API key",
    setup_steps=(
        "Sign in to ScrapeGraphAI and open the dashboard.",
        "Create or copy an API key and paste it here.",
    ),
    setup_note=(
        "Scrape, Extract, Search and Crawl spend API credits. treg checks the free Credits "
        "endpoint when you connect the key."
    ),
    auth_uri="", token_uri="",
    scopes={},
    client_id_setting="", client_secret_setting="",
    category="SEO",
    summary="Scrape and extract pages, search the web, crawl sites, and monitor pages for changes.",
    base_url="https://v2-api.scrapegraphai.com",
    docs_url="https://docs.scrapegraphai.com/api-reference/introduction",
    probe_path="/api/credits",
)

CLORO = OAuthProvider(
    service="cloro",
    display_name="cloro",
    auth_kind="key",
    token_label="API key",
    token_placeholder="sk_live_…",
    # cloro reads the key from Authorization. It accepts "Bearer <key>", "ApiKey <key>" and the bare
    # key; Bearer is the documented form, so that is the one treg sends. Header, so the key never
    # lands in a logged URL. Keys are `sk_live_` / `sk_test_` + 32 hex characters.
    setup_url="https://dashboard.cloro.com",
    setup_action_label="Get your cloro API key",
    setup_steps=(
        "Sign in to the cloro dashboard and open API keys.",
        "Create a key and copy it — the full key is shown only once.",
    ),
    setup_note=(
        "Every monitor call spends credits from your cloro balance (Google Search / Bing Search 3, "
        "Google AI Mode / Bing AI Mode / Gemini / Meta AI 4, ChatGPT 5; optional "
        "include flags and US state targeting add more). The free plan grants 500 credits a "
        "month, and up to 3,000 a month with the free-credit rewards. Connecting spends "
        "nothing — the probe is the free credit-balance route."
    ),
    auth_uri="", token_uri="",
    scopes={},
    client_id_setting="", client_secret_setting="",
    category="SEO",
    summary=(
        "Ask ChatGPT, Gemini, Google AI Mode, Bing AI Mode and Meta AI a prompt from supported "
        "countries and read the answer and its cited sources as structured data — plus "
        "Google Search, Google News and Bing Search SERPs."
    ),
    base_url="https://api.cloro.dev",
    docs_url="https://cloro.com/docs/api-reference/introduction",
    # Credit balance: free, charges nothing, and separates a bad key from a good one distinctly.
    # A well-formed but unknown key answers 401 INVALID_OR_EXPIRED_API_KEY, a malformed one 401
    # INVALID_API_KEY_FORMAT, and no header at all 401 MISSING_API_KEY. A valid key answers 200
    # with the balance.
    probe_path="/v1/credits",
)

QUERYINGAI = OAuthProvider(
    service="queryingai",
    display_name="Querying.ai",
    auth_kind="key",
    token_label="API key",
    token_placeholder="vt_…",
    token_header="Authorization",
    token_format="Bearer {secret}",
    setup_url="https://querying.ai/dashboard/keys",
    setup_action_label="Get your Querying.ai API key",
    setup_steps=(
        "Sign in to Querying.ai and open API Keys in the dashboard.",
        "Create an API key and copy it — the full key is shown only once.",
    ),
    setup_note=(
        "Connecting is free. Web search costs 0.5 credits for standard or 2 credits for pro. "
        "Extraction costs 0.3 credits per successful or timed-out URL. Other searches vary by "
        "tool and options. Perplexity and Microsoft Copilot require the Pro plan or higher."
    ),
    auth_uri="", token_uri="",
    scopes={},
    client_id_setting="", client_secret_setting="",
    category="SEO",
    summary=(
        "Ask ChatGPT, Perplexity, Gemini, Google AI Overviews, Google AI Mode, Bing AI Mode "
        "and Microsoft Copilot questions from supported countries. Search the web, Google, "
        "Google News and Google Maps, or extract content from web pages."
    ),
    base_url="https://api.querying.ai",
    docs_url="https://docs.querying.ai",
    probe_path="/v1/credits",
)


COMPANYENRICH = OAuthProvider(
    service="companyenrich",
    display_name="CompanyEnrich",
    auth_kind="key",
    token_label="API key",
    token_placeholder="your CompanyEnrich API key",
    # Authorization: Bearer {secret} — these are the defaults, spelled out because the API accepts
    # the key in NO other place: there is no query-param form and no alternate header.
    token_header="Authorization",
    token_format="Bearer {secret}",
    setup_url="https://app.companyenrich.com",
    setup_action_label="Get your CompanyEnrich API key",
    setup_steps=(
        "Sign up at app.companyenrich.com — new accounts start with 500 free credits.",
        "Open the dashboard and create an API token.",
        "Copy the token and paste it here.",
    ),
    setup_note=(
        "Enrichment, search and email lookups spend credits; counts, autocompletes, geo lookups, "
        "job status and the balance check are free."
    ),
    auth_uri="", token_uri="",
    scopes={},
    client_id_setting="", client_secret_setting="",
    category="Enrichment",
    summary=(
        "Enrich and search companies and people — firmographics, tech stack, funding, "
        "department headcount, lookalike accounts and work emails."
    ),
    base_url="https://api.companyenrich.com",
    docs_url="https://docs.companyenrich.com",
    # /v2/me is free (spends no credits), needs auth, and returns the credit balance — the natural key
    # check. A valid key gets 200 with {credits:{used,total}}; the key
    # "bogus123" gets a clean HTTP 401 with an application/problem+json body titled "Unauthorized"
    # whose detail reads "Invalid or no authorization token provided...",
    # as does a request with no Authorization header at all. No status-lies-about-the-key problem
    # here, so none of token_verify_field / token_ok_field / token_reject_field is needed, and the
    # default reject-on-status behavior is correct.
    probe_path="/v2/me",
)


FUNDABLE = OAuthProvider(
    service="fundable",
    display_name="Fundable",
    auth_kind="key",
    token_label="API key",
    token_placeholder="your Fundable API key",
    token_header="Authorization",
    token_format="Bearer {secret}",
    setup_url="https://www.tryfundable.ai/api-access/",
    setup_action_label="Get your Fundable API key",
    setup_steps=(
        "Sign up for a Fundable account.",
        "Open API Access and create an API key.",
        "Copy the key and paste it here.",
    ),
    auth_uri="", token_uri="",
    scopes={},
    client_id_setting="", client_secret_setting="",
    category="Enrichment",
    summary="Search companies, funding rounds, investors and people, and retrieve their funding histories.",
    base_url="https://www.tryfundable.ai/api/v1",
    docs_url="https://docs.tryfundable.ai",
    # Free industry search rejects a bogus key with HTTP 401 INVALID_API_KEY.
    probe_path="/industry/search?name=software",
)


OCEANIO = OAuthProvider(
    service="oceanio",
    display_name="Ocean.io",
    auth_kind="key",
    token_label="API token",
    token_placeholder="your Ocean.io API token",
    # The token rides in its own header, spelled `X-Api-Token` in the docs and `x-api-token` in the
    # OpenAPI spec; HTTP header names are case-insensitive, so both work. A query form
    # `?apiToken=<token>` ALSO works, but that would put the token in a URL the proxy records, so the
    # header wins — and sending BOTH at once is a documented 400 ("Conflicting API tokens provided in
    # query parameters and headers"), which is another reason to inject exactly one form.
    # `Authorization: Bearer <token>` is NOT accepted — it 403s exactly like a bogus token.
    token_header="X-Api-Token",
    token_format="{secret}",
    setup_url="https://app.ocean.io/settings/api-tokens",
    setup_action_label="Get your Ocean.io API token",
    setup_steps=(
        "Sign in to Ocean.io and open Account Settings → API Tokens.",
        "Click Generate new token and copy it — it is shown only once.",
    ),
    setup_note="API access is a paid-plan feature. Search, enrich, lookup, reveal and autocomplete all spend credits from one pool; the data-fields, warm-up and balance routes are free.",
    auth_uri="", token_uri="",
    scopes={},
    client_id_setting="", client_secret_setting="",
    category="Enrichment",
    summary="Company and people data with web traffic, tech stack and headcount growth — plus lookalike search from seed domains.",
    base_url="https://api.ocean.io",
    docs_url="https://app.ocean.io/docs/",
    # Free — GET /v2/data-fields returns the searchable industry/technology/region taxonomy and
    # consumes no credits. A bogus token gets a clean HTTP 403 here (body:
    # {"detail":"Current API token is not registered in our database"}), and a missing token gets
    # 403 {"detail":"API token should be provided in headers or query parameters"}, so the default
    # reject-on-status verify is enough — no token_verify_field / probe_reject_statuses needed.
    probe_path="/v2/data-fields",
)


ADYNTEL = OAuthProvider(
    service="adyntel",
    display_name="Adyntel",
    auth_kind="key",
    token_label="API key",
    token_placeholder="your Adyntel API key",
    token_location="json",
    token_param="api_key",
    token_format="{secret}",
    extra_credential_label="Account email",
    extra_credential_location="json",
    extra_credential_param="email",
    platform_extra_setting="platform_email_adyntel",
    extra_credential_note=(
        "Adyntel authenticates every request with both your API key and account email in the JSON "
        "body. Add the email after the key; treg injects both values server-side."
    ),
    setup_url="https://platform.adyntel.com/",
    setup_action_label="Get your Adyntel API key",
    setup_steps=(
        "Sign in to Adyntel and copy your API key.",
        "Paste the API key here, then add the email address for the same Adyntel account.",
    ),
    setup_note=(
        "Successful ad-library pages spend credits. Empty and rejected requests are not billed. "
        "Catalog tools expose controlled page-by-page calls; your own raw tool can use the full API."
    ),
    auth_uri="", token_uri="",
    scopes={},
    client_id_setting="", client_secret_setting="",
    category="Advertising",
    summary="Search public ads on Meta, LinkedIn, Google and TikTok, plus paid keyword data.",
    base_url="https://api.adyntel.com",
    docs_url="https://docs.adyntel.com/",
    probe_path="/facebook",
    probe_method="POST",
    probe_json={"company_domain": "treg-credential-check.invalid"},
    probe_reject_statuses=(401, 403),
    probe_deferred_statuses=(422,),
)


TOMBA = OAuthProvider(
    service="tomba",
    display_name="Tomba",
    auth_kind="key",
    token_label="API key",
    token_placeholder="your Tomba API key (ta_…)",
    token_header="X-Tomba-Key",
    token_format="{secret}",
    # The SECOND half of Tomba's credential pair. Without it only the email-count route answers.
    extra_credential_label="API secret",
    extra_credential_header="X-Tomba-Secret",
    extra_credential_setting="",  # deliberately unset — see the note above
    platform_extra_setting="platform_key_tomba_secret",  # tier 4 injects treg's OWN pair
    extra_credential_note=(
        "Tomba signs every request with two values. Paste the API key above, then add your API "
        "secret (ts_…) from the same page — without it only the email-count route will "
        "answer."
    ),
    setup_url="https://app.tomba.io/api",
    setup_action_label="Get your Tomba API key and secret",
    setup_steps=(
        "Sign in to Tomba and open the dashboard's API page.",
        "Copy BOTH the API key (ta_…) and the API secret (ts_…) — Tomba needs the pair.",
    ),
    setup_note=(
        "Finder, verification, enrichment and search calls spend credits (phone lookups cost 5); "
        "the usage check is free. A search that finds nothing is free, and a repeated identical "
        "search costs nothing for the rest of the month."
    ),
    auth_uri="", token_uri="",
    scopes={},
    client_id_setting="", client_secret_setting="",
    category="Enrichment",
    summary=(
        "Find and verify work emails and phone numbers, and enrich people and companies — from a "
        "name, a domain, a LinkedIn URL or an article byline."
    ),
    base_url="https://api.tomba.io",
    docs_url="https://docs.tomba.io/api",
    # /v1/usage is free but now needs the PAIR: a key alone 400s the same whether it is real or
    # bogus, so a 400 defers verification until the secret is added. Do NOT probe /v1/me (its body
    # leaks the account's secret_token) or /v1/account (401 "Invalid or expired JWT" for a good pair).
    probe_deferred_statuses=(400,),
    probe_path="/v1/usage",
)

TRESTLEIQ = OAuthProvider(
    service="trestleiq",
    display_name="TrestleIQ",
    auth_kind="key",
    token_label="API key",
    token_placeholder="your TrestleIQ API key",
    token_header="x-api-key",
    token_format="{secret}",
    setup_url="https://portal.trestleiq.com/",
    setup_action_label="Get your TrestleIQ API key",
    setup_steps=(
        "Sign in to the Trestle Developer Portal and open API keys.",
        "Create or copy an API key and paste it here.",
    ),
    setup_note=(
        "Phone, contact, and address validation are billed for every HTTP 200 response, including "
        "negative results. Missing required inputs are rejected by treg before reaching Trestle."
    ),
    auth_uri="", token_uri="", scopes={}, client_id_setting="", client_secret_setting="",
    category="Enrichment",
    summary="Validate phone numbers, contact details, and US postal addresses.",
    base_url="https://api.trestleiq.com",
    docs_url="https://docs.trestleiq.com/api-reference",
    # A bogus key returned 403; this provider-owned invalid-number sandbox
    # fixture returned 200. Trestle bills the probe as one Phone Validation query.
    probe_path="/3.0/phone_intel?phone=%2B13005550100&is_sandbox=true",
    probe_cost_micro=15_000,
)

HLRLOOKUP = OAuthProvider(
    service="hlrlookup",
    display_name="HLR Lookup",
    auth_kind="key",
    token_label="API key",
    token_placeholder="your HLR Lookup API key",
    token_location="json",
    token_param="api_key",
    token_format="{secret}",
    extra_credential_label="API secret",
    extra_credential_location="json",
    extra_credential_param="api_secret",
    platform_extra_setting="platform_key_hlrlookup_secret",
    extra_credential_note=(
        "HLR Lookup authenticates every request with an API key and an API secret in the JSON "
        "body. Add the secret after the key; treg injects both values server-side."
    ),
    setup_url="https://www.hlrlookup.com/",
    setup_action_label="Get your HLR Lookup API key and secret",
    setup_steps=(
        "Sign in to HLR Lookup and open the API settings in your account.",
        "Copy BOTH the API key and the API secret. Paste the key here, then add the secret.",
    ),
    setup_note=(
        "A live lookup of a mobile number spends one credit, two for a US mobile with usa_status. "
        "Landlines, numbers without coverage, bad formats and errors are free. The balance check "
        "treg uses to verify the pair is free."
    ),
    auth_uri="", token_uri="", scopes={}, client_id_setting="", client_secret_setting="",
    category="Enrichment",
    summary="Check whether a mobile number is live on its network right now, and which network serves it.",
    base_url="https://api.hlrlookup.com",
    docs_url="https://www.hlrlookup.com/knowledge",
    # Free. POST /apiv2/balance answers 200 {"Status":"OK","Credits":…} for a valid pair and 401
    # {"error":"UNAUTHORIZED"} when either half is wrong. The key alone always answers 400
    # BAD_REQUEST, valid or not, so the first connect step stores the key unchecked until the secret
    # is added; it is never labelled verified from that partial probe.
    probe_path="/apiv2/balance",
    probe_method="POST",
    probe_json={},
    probe_deferred_statuses=(400,),
)


FORAGER = OAuthProvider(
    service="forager",
    display_name="Forager",
    auth_kind="key",
    token_label="API key",
    token_placeholder="your Forager API key",
    token_header="X-API-KEY",
    token_format="{secret}",
    # Every paid route carries the account id the key belongs to: /api/{account_id}/datastorage/...
    # A wrong id answers 403, so the id is the second half of the credential and fills the path.
    extra_credential_label="Account ID",
    extra_credential_location="path",
    extra_credential_param="account_id",
    platform_extra_setting="platform_key_forager_account",
    extra_credential_note=(
        "Forager puts your account ID in the address of every data call. Add it after the key "
        "(My Account page, or accounts[0].id from GET /api/users/current/); treg fills it in "
        "wherever a path says {account_id}."
    ),
    setup_url="https://app.forager.ai/keys",
    setup_action_label="Get your Forager API key and account ID",
    setup_steps=(
        "Sign up at app.forager.ai and open API to create and copy a key.",
        "Copy your Account ID from the My Account page. Paste the key here, then add the ID.",
    ),
    setup_note=(
        "Lookups and searches spend plan credits only when they return data: a person or company "
        "search page is 1 credit, a job search page 2, a personal or work email 5, a phone number "
        "15 (9 with most_coverage). Counts, autocomplete and the balance check are free."
    ),
    auth_uri="", token_uri="", scopes={}, client_id_setting="", client_secret_setting="",
    category="Enrichment",
    summary=(
        "Find people, companies and job posts, look up a person by LinkedIn, email or phone, and "
        "get their phone numbers, personal and work emails, and a website's tech stack."
    ),
    base_url="https://api-v2.forager.ai",
    docs_url="https://docs.forager.ai/",
    # Free, and needs no account id: 200 with the user and its accounts for a good key, 403
    # {"detail": "Authentication credentials were not provided."} for a bad or missing one.
    probe_path="/api/users/current/",
    probe_reject_statuses=(401, 403),
)


PREDICTLEADS = OAuthProvider(
    service="predictleads",
    display_name="PredictLeads",
    auth_kind="key",
    token_label="API key : API token pair",
    token_placeholder="key:token — both values from Your Subscription Plans, joined by a colon",
    # PredictLeads authenticates with TWO secrets and BOTH must be present on every request
    # (key-only -> 401, token-only -> 401, both -> 200). The documented
    # transports are the X-Api-Key + X-Api-Token headers or api_key/api_token query params — but the
    # API ALSO accepts standard HTTP Basic with `key:token` (200 with the real pair,
    # 401 for a bogus pair), which fits the one-slot pasted credential exactly like DataForSEO's
    # login:password. Base64 is handled at paste time (token_encode), so `Basic {secret}` renders
    # the same at connect and on every proxy call, and neither value ever rides in a URL.
    token_format="Basic {secret}",
    token_encode="base64",
    setup_url="https://predictleads.com/subscription_plans",
    setup_action_label="Get your PredictLeads API key and token",
    setup_steps=(
        "Sign in to PredictLeads and open Your Subscription Plans.",
        "Copy BOTH the API key and the API token.",
        "Paste them here as one value joined by a colon: KEY:TOKEN",
    ),
    setup_note=(
        "Data calls spend credits (1 per request; discovery routes bill 1 per company returned). "
        "The subscription check is free, and new accounts get 100 credits a month at no cost."
    ),
    auth_uri="", token_uri="",
    scopes={},
    client_id_setting="", client_secret_setting="",
    category="Enrichment",
    summary=(
        "Company signals from 120M company websites — hiring, tech stack, news, funding, "
        "products, partners and website changes, all point-in-time."
    ),
    base_url="https://predictleads.com/api/v3",
    docs_url="https://docs.predictleads.com/v3/api_endpoints",
    # FREE - spends no credits (repeated calls leave monthly_credits_used unchanged). A bad pair
    # returns a clean 401 with
    # {"error":{"type":"unauthorized","message":"Authentication failed."}} — no body-field
    # trickery needed.
    probe_path="/api_subscription",
)


BLOOMBERRY = OAuthProvider(
    service="bloomberry",
    display_name="Bloomberry",
    auth_kind="key",
    token_label="API key",
    token_placeholder="your Bloomberry API key",
    # Documented: `Authorization: Bearer <key>` or an `api_key` query parameter. The header
    # keeps the key out of URLs.
    token_header="Authorization",
    token_format="Bearer {secret}",
    setup_url="https://app.bloomberry.com",
    setup_action_label="Get your Bloomberry API key",
    setup_steps=(
        "Sign up or sign in at bloomberry.com, then open the API section of the dashboard.",
        "Copy your API key.",
    ),
    setup_note=(
        "Data calls spend API credits: 1 per company tech stack, 2 per customer returned, "
        "10 per tech stack change returned, 0.2 per job posting returned. Counts (limit=0), "
        "vendor trends and the vendor list are free."
    ),
    auth_uri="", token_uri="",
    scopes={},
    client_id_setting="", client_secret_setting="",
    category="Enrichment",
    summary=(
        "Technographics: which companies use a software vendor, who just adopted or dropped one, "
        "a company's tech stack, and job postings that mention a technology."
    ),
    base_url="https://api.revealera.com",
    docs_url="https://docs.bloomberry.com",
    # FREE - spends no credits. An invalid key gets a clean 401
    # {"error":"You are not authorized!"}; a valid key gets 200 with monthly counts.
    probe_path="/vendors/trend.json?vendor_name=Salesforce%20CRM",
)


FINDYMAIL = OAuthProvider(
    service="findymail",
    display_name="Findymail",
    auth_kind="key",
    token_label="API key",
    token_placeholder="your Findymail API key",
    # Authorization: Bearer {secret} - the defaults.
    # The app is behind a bot wall for anonymous requests (every path answers 403), so the exact
    # deep link to the key page could not be confirmed from outside a session — this points at the
    # app root, which is always correct. Deep-link it once someone with a session checks.
    setup_url="https://app.findymail.com/",
    setup_action_label="Get your Findymail API key",
    setup_steps=(
        "Sign in to Findymail and open Settings → API.",
        "Create an API key and copy it.",
    ),
    setup_note=(
        "Finding emails, phones and company data spends finder credits; verifying an address spends a "
        "separate verifier pool. Misses are free, and the credit check itself costs nothing."
    ),
    auth_uri="", token_uri="",
    scopes={},
    client_id_setting="", client_secret_setting="",
    category="Enrichment",
    summary="Find and verify B2B work emails, phones, company profiles and tech stacks — you only pay for verified results.",
    base_url="https://app.findymail.com/api",
    docs_url="https://app.findymail.com/docs/",
    # /credits is free and returns both credit pools.
    #
    # THE LOAD-BEARING QUIRK: Findymail is a Laravel app that only speaks JSON when asked. Our probe
    # sends no `Accept` header, so a BAD key does not 401 — it 302-redirects to the HTML login page.
    # 302 is < 400, so the default "any >=400 is a bad key" rule would have ACCEPTED a garbage key.
    # Two gates close it:
    #   probe_reject_statuses names 302 explicitly (with Accept: application/json the same request
    #       returns 401 {"message":"Unauthenticated."}, so both statuses are listed), and
    #   token_verify_field reads `email` off the JSON body — the account's login address, present on
    #       every valid response and absent from the redirect (empty payload) — so a wrong path or an
    #       unexpected status cannot slip through either.
    # Do NOT use `credits` as the verify field: an account that has spent its allowance returns 0,
    # which is falsy, and a valid key would be rejected.
    probe_path="/credits",
    probe_reject_statuses=(302, 401, 403),
    token_verify_field="email",
)

DESCOVO = OAuthProvider(
    service="descovo", display_name="Descovo", auth_kind="key",
    token_label="API key", token_placeholder="your Descovo API key",
    token_header="Authorization", token_format="Bearer {secret}",
    setup_url="https://descovo.com/app/keys",
    setup_action_label="Get your Descovo API key",
    setup_steps=("Sign in to Descovo (new accounts start with 500 credits) and open API keys.",
                 "Create a key and copy it."),
    setup_note=(
        "Search is 1 credit per person, company or job returned; counts are free. A reveal is "
        "charged only for the fields it finds: 2 credits for a work email, 3 for a direct phone. "
        "A match or live profile is 2. Misses and the balance check are free."
    ),
    auth_uri="", token_uri="", scopes={}, client_id_setting="", client_secret_setting="",
    category="Enrichment",
    summary=(
        "Search people, companies and job posts, reveal a person's work email, personal email or "
        "phone from LinkedIn, match and live-refresh profiles, and verify emails."
    ),
    base_url="https://api.descovo.com/v1",
    docs_url="https://descovo.com/docs/rest",
    # Free: 200 {"data": {"available", "used", "limit", "resetsOn"}} for a good key; 403
    # {"error": {"code": "forbidden"}} for a bad one.
    probe_path="/credits",
)


UPCELL = OAuthProvider(
    service="upcell", display_name="Upcell", auth_kind="key",
    token_label="API key", token_placeholder="your Upcell API key",
    token_header="Authorization", token_format="{secret}",
    setup_url="https://upcell.io",
    setup_action_label="Ask Upcell for an API key",
    setup_steps=("Contact Upcell; API keys are issued by their team, not self-serve.",
                 "Copy the key they send you."),
    setup_note=(
        "A mobile number found is charged; a lookup with no number and the usage check are free."
    ),
    auth_uri="", token_uri="", scopes={}, client_id_setting="", client_secret_setting="",
    category="Enrichment",
    summary="Find a person's mobile number from LinkedIn, an email, or their name and company.",
    base_url="https://app.upcell.io",
    docs_url="https://api.upcell.io/docs/dataenrichment/data-enrichment-api",
    # Free: 200 {"valid": true, ...} for a good key; 401 {"error": "Invalid API key"} for a bad one.
    probe_path="/validate-api-key", probe_method="POST",
)


SURFE = OAuthProvider(
    service="surfe", display_name="Surfe", auth_kind="key",
    token_label="API key", token_placeholder="your Surfe API key",
    token_header="Authorization", token_format="Bearer {secret}",
    setup_url="https://app.surfe.com/api-settings",
    setup_action_label="Get your Surfe API key",
    setup_steps=("Sign in to Surfe and open API Settings.",
                 "Create an API key and copy it; each user has one key at a time."),
    setup_note=(
        "A mobile number found is charged; a lookup with no number and the credit check are free."
    ),
    auth_uri="", token_uri="", scopes={}, client_id_setting="", client_secret_setting="",
    category="Enrichment",
    summary="Find a person's mobile number from LinkedIn, or their name and company.",
    base_url="https://api.surfe.com",
    docs_url="https://developers.surfe.com/",
    # Free: 200 with the credit balances for a good key; 401 for a bad one.
    probe_path="/v1/credits",
)


DATALEGION = OAuthProvider(
    service="datalegion", display_name="Data Legion", auth_kind="key",
    token_label="API key", token_placeholder="your Data Legion API key",
    token_header="API-Key", token_format="{secret}",
    setup_url="https://www.datalegion.ai/dashboard/api-keys",
    setup_action_label="Get your Data Legion API key",
    setup_steps=("Sign up at Data Legion; a new team starts on a free trial.",
                 "Open API Keys in the dashboard, create a key and copy it."),
    setup_note=(
        "One credit is one record returned; a lookup or search that finds nothing is free, and so "
        "are the clean, validate and hash helpers. Data Legion issues one key per product, and a "
        "key answers only its own product's tools: your key serves the products your team bought."
    ),
    auth_uri="", token_uri="", scopes={}, client_id_setting="", client_secret_setting="",
    category="Enrichment",
    summary=(
        "Enrich a person or company, find a person's mobile, work email or personal email, search "
        "people and companies by filters, SQL or a plain-English description, and clean, validate "
        "or hash identifiers."
    ),
    base_url="https://api.datalegion.ai",
    docs_url="https://www.datalegion.ai/docs/introduction",
    # Free: 200 {"valid": true, ...} for a good key; 401 {"error": "unauthorized"} for a bad one.
    probe_path="/utility/validate",
    probe_method="POST",
    probe_json={"full_name": "Jane Roe"},
)


MILLIONPHONES = OAuthProvider(
    service="millionphones", display_name="MillionPhones", auth_kind="key",
    token_label="API key", token_placeholder="mp_live_...",
    token_header="x-api-key", token_format="{secret}",
    setup_url="https://millionphones.com/api-keys",
    setup_action_label="Get your MillionPhones API key",
    setup_steps=("Sign in to MillionPhones (a free account needs no card) and open API keys.",
                 "Create a key and copy it; it starts with mp_live_."),
    setup_note=(
        "A found mobile number is 10 credits, a found work email 1 (free once the phone is "
        "unlocked), a phone check 1, an email check 0.1, and each new person or company in a "
        "search 0.1. Misses, repeats, counts, filters and the balance check are free."
    ),
    auth_uri="", token_uri="", scopes={}, client_id_setting="", client_secret_setting="",
    category="Enrichment",
    summary=(
        "Find a person's mobile number and work email from LinkedIn or name and company, verify "
        "phones and emails, and search people and companies."
    ),
    base_url="https://millionphones.com/v1",
    docs_url="https://millionphones.com/docs",
    # Free: 200 {"remaining", "used", "plan"} for a good key, even one with 0 credits left;
    # 401 {"error": "Invalid API key."} for a bad one.
    probe_path="/credits",
)


ANYMAILFINDER = OAuthProvider(
    service="anymailfinder", display_name="Anymail Finder", auth_kind="key",
    token_label="API key", token_placeholder="your Anymail Finder API key",
    token_header="Authorization", token_format="{secret}",
    setup_url="https://app.anymailfinder.com/api",
    setup_action_label="Get your Anymail Finder API key",
    setup_steps=("Sign in to Anymail Finder and open the API page.",
                 "Enable the API if needed, then copy the key."),
    setup_note="Email searches and verification use credits; the account balance check is free.",
    auth_uri="", token_uri="", scopes={}, client_id_setting="", client_secret_setting="",
    category="Enrichment",
    summary="Find verified work emails by person, company or decision-maker role, and verify addresses.",
    base_url="https://api.anymailfinder.com",
    docs_url="https://anymailfinder.com/email-finder-api/docs",
    probe_path="/v5.1/account", token_verify_field="email",
)

ENROW = OAuthProvider(
    service="enrow", display_name="Enrow", auth_kind="key",
    token_label="API key", token_placeholder="your Enrow API key",
    token_header="x-api-key", token_format="{secret}",
    setup_url="https://app.enrow.io/",
    setup_action_label="Get your Enrow API key",
    setup_steps=("Sign in to Enrow and open API Settings.", "Copy your API key."),
    setup_note="Email and phone searches use credits; the account check is free.",
    auth_uri="", token_uri="", scopes={}, client_id_setting="", client_secret_setting="",
    category="Enrichment",
    summary="Find and verify professional emails and find phone numbers.",
    base_url="https://api.enrow.io",
    docs_url="https://docs.enrow.io/api-overview",
    probe_path="/account/info",
)


FILTRAT = OAuthProvider(
    service="filtrat", display_name="Filtrat", auth_kind="key",
    token_label="API key", token_placeholder="your Filtrat API key (ak_…)",
    token_header="Authorization", token_format="Bearer {secret}",
    setup_url="https://filtrat.io/app/api",
    setup_action_label="Get your Filtrat API key",
    setup_steps=("Sign in to Filtrat and open API & Integrations.", "Create an API key and copy it."),
    setup_note="Verifications and found emails spend credits; unknown, catch-all and not-found answers and the account check are free.",
    auth_uri="", token_uri="", scopes={}, client_id_setting="", client_secret_setting="",
    category="Enrichment",
    summary="Verify email addresses (with catch-all resolution) and find work emails from a name and domain.",
    base_url="https://filtrat.io/v1",
    docs_url="https://filtrat.io/v1/docs",
    probe_path="/credits/balance",  # free; a bad key gets 401
)

FILTRAT_FINDER = OAuthProvider(
    service="filtrat-finder", display_name="Filtrat Email Finder", auth_kind="key",
    token_label="API key", token_placeholder="your Filtrat API key (ak_…)",
    token_header="Authorization", token_format="Bearer {secret}",
    setup_url="https://filtrat.io/app/api",
    setup_action_label="Get your Filtrat API key",
    setup_steps=("Sign in to Filtrat and open API & Integrations.", "Create an API key and copy it."),
    setup_note="Found emails spend credits; not-found answers and the account check are free.",
    auth_uri="", token_uri="", scopes={}, client_id_setting="", client_secret_setting="",
    category="Enrichment",
    summary="Find work emails from a name and company domain, confirmed on catch-all domains too.",
    base_url="https://filtrat.io/v1",
    docs_url="https://filtrat.io/v1/docs",
    probe_path="/credits/balance",  # free; a bad key gets 401
)



DROPCONTACT = OAuthProvider(
    service="dropcontact", display_name="Dropcontact", auth_kind="key",
    token_label="API key", token_placeholder="your Dropcontact API key",
    token_header="X-Access-Token", token_format="{secret}",
    setup_url="https://app.dropcontact.com/",
    setup_action_label="Get your Dropcontact API key",
    setup_steps=("Sign in to Dropcontact and open Integrations & API.",
                 "Copy your API key and paste it here."),
    setup_note="Email and contact enrichment spend credits on verified results. Connection verification reads the balance without spending a credit.",
    auth_uri="", token_uri="", scopes={}, client_id_setting="", client_secret_setting="",
    category="Enrichment",
    summary="Find and verify B2B work emails, enrich contacts and companies, and clean job titles.",
    base_url="https://api.dropcontact.com",
    docs_url="https://developer.dropcontact.com/",
    probe_path="/v1/enrich/all", probe_method="POST", probe_json={"data": [{}]},
    token_reject_field="error",
)


BRANDDEV = OAuthProvider(
    service="branddev",
    display_name="Context",
    auth_kind="key",
    token_label="API key",
    token_placeholder="your Context API key",
    # token_header / token_format default to Authorization: Bearer {secret} — which is exactly
    # what this API wants (on the Context.dev host).
    setup_url="https://context.dev",
    setup_action_label="Get your Context API key",
    setup_steps=(
        "Create a Context account.",
        "Open the dashboard's API keys page and copy your key.",
    ),
    setup_note="Context calls spend credits; the response reports credits_consumed. "
               "Brand records cost 10 credits and basic web requests start at 1 credit.",
    auth_uri="", token_uri="",
    scopes={},
    client_id_setting="", client_secret_setting="",
    category="Enrichment",
    summary="Search, scrape, map and crawl the web, or turn a company identifier into a brand "
            "profile with logos, colors, fonts, socials and industry codes.",
    base_url="https://api.context.dev/v1",
    docs_url="https://docs.context.dev",
    # There is NO free account/usage route on this API (every /v1/account, /v1/usage, /v1/key
    # guess answers 403 "does not exist"). The probe is therefore the Coresignal pattern: call
    # the data route with NO parameters. On the Context.dev host:
    #   valid key   -> 400 {"error_code":"INPUT_VALIDATION_ERROR", ... credits_consumed: 0}
    #   bogus key   -> 401 {"error_code":"NOT_FOUND","message":"API key not found …"}
    # so 400 must count as "key accepted" and only 401/403 as a rejection. The probe is FREE.
    probe_path="/brand/retrieve",
    probe_reject_statuses=(401, 403),
)


ICYPEAS = OAuthProvider(
    service="icypeas",
    display_name="Icypeas",
    auth_kind="key",
    token_label="API key",
    token_placeholder="your Icypeas API key",
    # The key rides RAW in the Authorization header — no "Bearer", no scheme prefix. The account
    # also exposes an API *secret*, but that only signs INBOUND webhooks; no request needs it, so a
    # single pasted key serves every endpoint.
    token_header="Authorization",
    token_format="{secret}",
    setup_url="https://app.icypeas.com",
    setup_action_label="Get your Icypeas API key",
    setup_steps=(
        "Sign in to Icypeas and open the API section in the sidebar.",
        "Enable API access, then copy your API key.",
    ),
    setup_note="Email finding, phone search, scraping and lead-database rows spend credits; counting matches and reading results are free. A found phone costs 20 credits, and a miss is free.",
    auth_uri="", token_uri="",
    scopes={},
    client_id_setting="", client_secret_setting="",
    category="Enrichment",
    summary="Find and verify work emails, find phone numbers, scan domains, reverse-lookup profiles, and search a people and company database.",
    base_url="https://app.icypeas.com/api",
    docs_url="https://api-doc.icypeas.com/",
    # The results-read route is free and needs no prior search. A body of only {"limit": 1}
    # is now a 200 validation error (mode or id is required). {"mode": "single", "limit": 1}
    # answers 200 {"success": true} for a valid key. A garbage key answers
    # 401 {"error":"UserNotFoundError","code":"user_not_found_error"}.
    probe_path="/bulk-single-searchs/read",
    probe_method="POST",
    probe_json={"mode": "single", "limit": 1},
)


FIRMABLE = OAuthProvider(
    service="firmable",
    display_name="Firmable",
    auth_kind="key",
    token_label="API key",
    token_placeholder="your Firmable partner API key",
    token_header="Authorization",
    token_format="Bearer {secret}",
    setup_url="https://developer.firmable.ai/pricing",
    setup_action_label="See Firmable pricing",
    setup_steps=(
        "Firmable issues the partner key and partner ID directly. Contact support@firmable.ai.",
    ),
    setup_note=(
        "Company or person profile $0.25, tech stack $2.00, AI adoption $0.25 "
        "(with evidence $3.00), yes/no answer $0.0625 (with reasoning $0.125)."
    ),
    auth_uri="", token_uri="",
    scopes={},
    client_id_setting="", client_secret_setting="",
    category="Enrichment",
    summary=(
        "Company and people data across 13 markets, with the source and date on every fact: "
        "profiles, tech stack, yes/no decisions and AI adoption."
    ),
    base_url="https://api.firmable.com",
    docs_url="https://docs.firmable.com",
    # No free route in the partner API. A valid key with no identifier answers 400 and is not
    # charged; an invalid key answers 401. TO CONFIRM with the Treg key.
    probe_path="/partner/treg/companies/enrich",
    probe_reject_statuses=(401, 403),
)


MAPSDATA = OAuthProvider(
    service="mapsdata",
    display_name="MapsData",
    auth_kind="key",
    token_label="API key",
    token_placeholder="mdk_live_…",
    token_header="Authorization",
    token_format="Bearer {secret}",
    setup_url="https://mapsdata.ai/settings/api-keys",
    setup_action_label="Get your MapsData API key",
    setup_steps=(
        "Sign in to MapsData and open Settings, then API keys.",
        "Create a key and copy it. It is shown once.",
    ),
    setup_note=(
        "A scrape spends one Scraping Credit per lead delivered with an email; leads without one "
        "are free. Category, region, usage and job reads are free, and so is connection "
        "verification. API access comes with every paid plan, including the trial."
    ),
    auth_uri="", token_uri="",
    scopes={},
    client_id_setting="", client_secret_setting="",
    category="Enrichment",
    summary="Build lists of local businesses from Google Maps, with each one's email, phone, website and rating.",
    base_url="https://mapsdata.ai/api/v1",
    docs_url="https://mapsdata.ai/api",
    probe_path="/usage",  # free; a bogus Bearer key answers 401 {"error": {"code": "invalid_api_key"}}
)


LEADSFORGE = OAuthProvider(
    service="leadsforge",
    display_name="LeadsForge",
    auth_kind="key",
    token_label="API key",
    token_placeholder="your LeadsForge API key",
    # The vendor's Swagger declares a bare `apiKey` in the Authorization header, and the API accepts
    # BOTH the raw key and `Bearer <key>` (both return 200 on /balance). We send the
    # Bearer form — these are the transport defaults, spelled out here because the spec is ambiguous.
    token_header="Authorization",
    token_format="Bearer {secret}",
    setup_url="https://app.leadsforge.ai/",
    setup_action_label="Get your LeadsForge API key",
    setup_steps=(
        "Sign in to LeadsForge at app.leadsforge.ai.",
        "Open Settings → API and create an API key.",
        "Copy the key.",
    ),
    setup_note=(
        "Lead search and the filter lists are free; you spend credits only to reveal a contact "
        "channel (1 credit an email or LinkedIn URL, 10 a mobile number). New accounts get 100 "
        "free credits."
    ),
    auth_uri="", token_uri="",
    scopes={},
    client_id_setting="", client_secret_setting="",
    category="Enrichment",
    summary="Search 500M+ B2B contacts and reveal their work email, mobile number or LinkedIn profile.",
    # The /public/v1 prefix is load-bearing: the bare host answers 200 with an EMPTY body and every
    # unprefixed path 404s {"message":"Not Found"}, which is why an unprefixed probe looks alive but
    # verifies nothing.
    base_url="https://api.leadsforge.ai/public/v1",
    docs_url="https://api.leadsforge.ai/public/swagger/doc.json",
    # Free, and it rejects cleanly: a bogus key returns 401 {"message":"invalid api key",
    # "code":"invalid_api_key"} and a missing key 401 {"message":"missing api key"}. No
    # token_verify_field / probe_reject_statuses needed - the status alone is honest.
    probe_path="/balance",
)


VILLAGE = OAuthProvider(
    service="village",
    display_name="Village.ai",
    auth_kind="key",
    token_label="API token",
    token_placeholder="your Village.ai API token",
    token_header="Authorization",
    token_format="Bearer {secret}",
    setup_url="https://village.ai/settings#api-token",
    setup_action_label="Get your Village.ai API token",
    setup_steps=(
        "Sign in to Village.ai and open Settings, then API Token.",
        "Copy your personal API token. It acts as you, so keep it private.",
    ),
    setup_note=(
        "Cached lookups are free, every account gets 100 credits a month with no credit card, and "
        "email reveals are pay-on-success: no email found, no credit."
    ),
    auth_uri="", token_uri="",
    scopes={},
    client_id_setting="", client_secret_setting="",
    category="Enrichment",
    summary=(
        "Find the warmest intro path through your team to any person or company. Free cached "
        "people, company and reverse email enrichment for sales, recruiting, fundraising and job "
        "search."
    ),
    base_url="https://api.village.ai",
    docs_url="https://docs.village.ai/api-reference/introduction",
    probe_path="/v2/user/me",  # free; a bad token gets HTTP 401 (verified live 2026-10-07)
)

VAQUILL = OAuthProvider(
    service="vaquill",
    display_name="Vaquill AI",
    auth_kind="key",
    token_label="API key",
    token_placeholder="your Vaquill API key (vq_key_...)",
    # Vaquill also accepts `Authorization: Bearer <key>`.
    token_header="X-API-Key",
    token_format="{secret}",
    setup_url="https://app.vaquill.ai/developer",
    setup_action_label="Get your Vaquill API key",
    setup_steps=(
        "Sign up or sign in to Vaquill and open the Developer page.",
        "Create an API key and copy it.",
    ),
    setup_note="Vaquill charges by usage. Checking your balance is free.",
    auth_uri="", token_uri="",
    scopes={},
    client_id_setting="", client_secret_setting="",
    category="Research & public data",
    summary="Search US statutes, regulations, court opinions and bills, resolve legal citations, and read the full text.",
    base_url="https://api.vaquill.ai/api/v1",
    docs_url="https://www.vaquill.ai/docs/api-guide/quickstart",
    probe_path="/credits/balance",  # free; an invalid key gets a 401 here
)

ATLY = OAuthProvider(
    service="atly",
    display_name="Atly",
    auth_kind="key",
    token_label="API key",
    token_placeholder="your Atly API key (atly_…)",
    # Atly also accepts `Authorization: Bearer <key>`.
    token_header="X-API-Key",
    token_format="{secret}",
    setup_url="https://agentic-api.atly.com/v2/docs",
    setup_action_label="Get a free Atly API key",
    setup_steps=(
        "POST https://agentic-api.atly.com/v2/keys with {\"email\": \"you@example.com\"}; the key comes back in the response.",
        "Optional: POST https://agentic-api.atly.com/v2/keys/verify with {\"email\", \"code\"} (the 6-digit code emailed to you), sending the key as X-API-Key, to move that key to the verified daily quota.",
    ),
    setup_note="Every operation is free. A key is limited by a daily quota, larger once its email is verified.",
    auth_uri="", token_uri="",
    scopes={},
    client_id_setting="", client_secret_setting="",
    category="Research & public data",
    summary="Find places by intent (work friendly, gluten free, cappuccino) near a city or point, ranked by a score from reviews, with quotable review statements.",
    base_url="https://agentic-api.atly.com/v2",
    docs_url="https://agentic-api.atly.com/v2/docs",
    probe_path="/keys/me",  # free, uses no quota; a bad key gets HTTP 401 (verified live 2026-10-27)
)


INFLUENCERSCLUB = OAuthProvider(
    service="influencersclub",
    display_name="influencers.club",
    auth_kind="key",
    token_label="API key",
    token_placeholder="your influencers.club API key (a JWT, eyJ…)",
    # `Authorization: Bearer <key>` — the transport defaults. The key is a long-lived JWT minted in
    # the dashboard; the API's own OAuth credentials ride the same header, but treg only takes the key.
    token_header="Authorization",
    token_format="Bearer {secret}",
    setup_url="https://dashboard.influencers.club/api",
    setup_action_label="Get your influencers.club API key",
    setup_steps=(
        "Sign in to influencers.club and open the dashboard's API page.",
        "Create an API key and copy it (it is shown once).",
    ),
    setup_note=(
        "Credits are spent only when data comes back: discovery is 0.01 credit per creator returned, "
        "a profile enrich 0.2, analytics 0.8, a full enrich 1. The dictionaries and the credit check "
        "are free. New accounts get 10 free credits."
    ),
    auth_uri="", token_uri="",
    scopes={},
    client_id_setting="", client_secret_setting="",
    category="Enrichment",
    summary="Find and enrich creators across Instagram, YouTube, TikTok, Twitch, X and OnlyFans — filters or a plain-language brief, then profile, audience, email, posts and lookalikes.",
    base_url="https://api-dashboard.influencers.club",
    docs_url="https://docs.influencers.club/",
    # Free and rejects cleanly: a bogus key answers 401 {"detail":"Token is invalid",
    # "code":"authentication_failed"}, a missing one 401 "Authentication credentials were not
    # provided." THE TRAILING SLASH IS LOAD-BEARING: it is a Django app,
    # and the slash-less path 301s, which the probe would read as "not a 401" (the Akta trap).
    probe_path="/public/v1/accounts/credits/",
)


# Market data API-key providers.

COINGECKO = OAuthProvider(
    service="coingecko",
    display_name="CoinGecko",
    auth_kind="key",
    token_label="API key",
    token_placeholder="your CoinGecko Pro API key",
    token_header="x-cg-pro-api-key",
    token_format="{secret}",  # raw key, no Bearer prefix
    setup_url="https://www.coingecko.com/en/developers/dashboard",
    setup_action_label="Get your CoinGecko API key",
    setup_steps=(
        "Sign up for a CoinGecko API plan (Basic and up) and open the developer dashboard.",
        "Create an API key and copy it.",
    ),
    # The distinction that will bite users: free "demo" keys ride a DIFFERENT host
    # (api.coingecko.com) with a different header, and that host answers 200 to anything — so a demo
    # key can never be verified here. Saying so up front beats a confusing rejection.
    setup_note="Needs a paid (Pro) key. Free demo keys use a different host and will not verify.",
    auth_uri="", token_uri="",
    scopes={},
    client_id_setting="", client_secret_setting="",
    category="Market data",
    summary="Crypto prices, market caps, volume and history across 17,000+ coins and 1,000+ exchanges.",
    base_url="https://pro-api.coingecko.com/api/v3",
    docs_url="https://docs.coingecko.com/reference/authentication",
    # Free probe; validity is the HTTP status. A bogus key answers 401
    # {"status":{"error_code":10002,...}} on the pro host, so the default reject-on-status works.
    probe_path="/ping",
)


POLYGON = OAuthProvider(
    service="polygon",
    display_name="Polygon.io",
    auth_kind="key",
    token_label="API key",
    token_placeholder="your Polygon API key",
    token_header="Authorization",
    token_format="Bearer {secret}",
    setup_url="https://polygon.io/dashboard/keys",
    setup_action_label="Get your Polygon API key",
    setup_steps=(
        "Sign up at polygon.io (rebranding to Massive) and open Dashboard → API Keys.",
        "Copy the default key, or create one per environment.",
    ),
    setup_note="The free tier is 5 requests/min with 15-minute delayed data — fine for verifying.",
    auth_uri="", token_uri="",
    scopes={},
    client_id_setting="", client_secret_setting="",
    category="Market data",
    summary="US stocks, options, indices, forex and crypto — real-time and deep history, tick-level.",
    base_url="https://api.polygon.io",
    docs_url="https://polygon.io/docs",
    # Free-tier listable reference call; a bogus key answers 401 "Unknown API Key", so the default
    # reject-on-status works.
    probe_path="/v3/reference/tickers?limit=1",
)

FINNHUB = OAuthProvider(
    service="finnhub",
    display_name="Finnhub",
    auth_kind="key",
    token_label="API key",
    token_placeholder="your Finnhub API key",
    token_header="X-Finnhub-Token",
    token_format="{secret}",
    setup_url="https://finnhub.io/dashboard",
    setup_action_label="Get your Finnhub API key",
    setup_steps=(
        "Register at finnhub.io (no card needed) and open the dashboard.",
        "Copy the API key shown at the top.",
    ),
    # Their free tier's terms, said before it bites: personal use only.
    setup_note="Free-tier keys are licensed for personal, non-commercial use — a product needs a paid plan.",
    auth_uri="", token_uri="",
    scopes={},
    client_id_setting="", client_secret_setting="",
    category="Market data",
    summary="Real-time quotes, company fundamentals, earnings, and news sentiment.",
    base_url="https://finnhub.io/api/v1",
    docs_url="https://finnhub.io/docs/api",
    # One free-tier quote; a bogus key answers 401 {"error":"Invalid API key."}.
    probe_path="/quote?symbol=AAPL",
)

TWELVEDATA = OAuthProvider(
    service="twelvedata",
    display_name="Twelve Data",
    auth_kind="key",
    token_label="API key",
    token_placeholder="your Twelve Data API key",
    token_location="query",
    token_param="apikey",
    token_format="{secret}",
    setup_url="https://twelvedata.com/account/api-keys",
    setup_action_label="Get your Twelve Data API key",
    setup_steps=(
        "Create a Twelve Data account (free Basic plan: 800 requests/day).",
        "Open Account → API keys and copy the key.",
    ),
    auth_uri="", token_uri="",
    scopes={},
    client_id_setting="", client_secret_setting="",
    category="Market data",
    summary="Equities, forex and crypto quotes and time series across global exchanges.",
    base_url="https://api.twelvedata.com",
    docs_url="https://twelvedata.com/docs",
    # One-credit quote; a bogus key answers 401 {"code":401,...}.
    probe_path="/quote?symbol=AAPL",
)

FMP = OAuthProvider(
    service="fmp",
    display_name="Financial Modeling Prep",
    auth_kind="key",
    token_label="API key",
    token_placeholder="your FMP API key",
    token_location="query",
    token_param="apikey",
    token_format="{secret}",
    setup_url="https://site.financialmodelingprep.com/developer/docs/dashboard",
    setup_action_label="Get your FMP API key",
    setup_steps=(
        "Create an FMP account (free tier: 250 requests/day).",
        "Open the developer dashboard and copy the API key.",
    ),
    auth_uri="", token_uri="",
    scopes={},
    client_id_setting="", client_secret_setting="",
    category="Market data",
    summary="Company fundamentals: statements, ratios, profiles, earnings and institutional data.",
    base_url="https://financialmodelingprep.com/api/v3",
    docs_url="https://site.financialmodelingprep.com/developer/docs",
    # Free-tier profile call; a bogus key answers 401 {"Error Message": ...}.
    probe_path="/profile/AAPL",
)

EODHD = OAuthProvider(
    service="eodhd",
    display_name="EODHD",
    auth_kind="key",
    token_label="API token",
    token_placeholder="your EODHD API token",
    token_location="query",
    token_param="api_token",
    token_format="{secret}",
    setup_url="https://eodhd.com/cp/settings",
    setup_action_label="Get your EODHD API token",
    setup_steps=(
        "Register at eodhd.com and open Settings.",
        "Copy the API token.",
    ),
    auth_uri="", token_uri="",
    scopes={},
    client_id_setting="", client_secret_setting="",
    category="Market data",
    summary="End-of-day and historical prices across 70+ global exchanges, plus fundamentals.",
    base_url="https://eodhd.com/api",
    docs_url="https://eodhd.com/financial-apis/",
    # A bogus key answers 401 with a PLAIN-TEXT body ("Unauthenticated") — fine, the connect verify
    # only JSON-parses JSON responses and rejects on status.
    probe_path="/eod/AAPL.US?fmt=json",
)

MARKETSTACK = OAuthProvider(
    service="marketstack",
    display_name="Marketstack",
    auth_kind="key",
    token_label="API access key",
    token_placeholder="your Marketstack access key",
    token_location="query",
    token_param="access_key",
    token_format="{secret}",
    setup_url="https://marketstack.com/dashboard",
    setup_action_label="Get your Marketstack access key",
    setup_steps=(
        "Sign up at marketstack.com (free plan available).",
        "Copy the API access key from the dashboard.",
    ),
    auth_uri="", token_uri="",
    scopes={},
    client_id_setting="", client_secret_setting="",
    category="Market data",
    summary="Global end-of-day and intraday stock prices — simple, cheap, 70+ exchanges.",
    base_url="https://api.marketstack.com/v1",
    docs_url="https://marketstack.com/documentation",
    # A bogus key answers 401 {"error":{"code":"invalid_access_key",...}}.
    probe_path="/eod?symbols=AAPL",
)

TIINGO = OAuthProvider(
    service="tiingo",
    display_name="Tiingo",
    auth_kind="key",
    token_label="API token",
    token_placeholder="your Tiingo API token",
    token_header="Authorization",
    token_format="Token {secret}",
    setup_url="https://www.tiingo.com/account/api/token",
    setup_action_label="Get your Tiingo API token",
    setup_steps=(
        "Create a Tiingo account and open Account → API.",
        "Copy the API token.",
    ),
    auth_uri="", token_uri="",
    scopes={},
    client_id_setting="", client_secret_setting="",
    category="Market data",
    summary="Equities with 30+ years of history, plus curated news and fundamentals.",
    base_url="https://api.tiingo.com",
    docs_url="https://www.tiingo.com/documentation/general/overview",
    # NOT /api/test — that endpoint answers 200 with prose for a BAD key ("Auth Token was not
    # correct"), the Apollo trap. The daily-metadata endpoint 403s cleanly {"detail":"Invalid
    # token."}, so reject-on-status works with this probe instead.
    probe_path="/tiingo/daily/aapl",
)


FINANCIALDATASETS = OAuthProvider(
    service="financialdatasets",
    display_name="Financial Datasets",
    auth_kind="key",
    token_label="API key",
    token_placeholder="your Financial Datasets API key",
    token_header="X-API-KEY",
    token_format="{secret}",
    setup_url="https://www.financialdatasets.ai/",
    setup_action_label="Get your Financial Datasets API key",
    setup_steps=(
        "Create or sign in to a Financial Datasets account.",
        "Open the dashboard, create an API key, and copy it.",
    ),
    setup_note=(
        "Financial Datasets uses prepaid Credits. Connecting checks one real-time US stock "
        "snapshot, which is listed at $0.02; an empty-Credits 402 still proves the key is valid."
    ),
    auth_uri="", token_uri="",
    scopes={},
    client_id_setting="", client_secret_setting="",
    category="Market data",
    summary=(
        "US public-company financial statements, metrics, filings, ownership, earnings, news "
        "and stock prices, plus major-central-bank interest rates."
    ),
    base_url="https://api.financialdatasets.ai",
    docs_url="https://docs.financialdatasets.ai/",
    # Discovery helpers accept anonymous requests and cannot validate a pasted key. A snapshot is
    # the smallest authenticated data request. Keep this absolute and probe_path empty: connect-time
    # verification only, with no recurring health check saved onto the provisioned tool.
    probe_url="https://api.financialdatasets.ai/prices/snapshot?ticker=AAPL",
    probe_path="",
    # 402 means the key was accepted but its prepaid Credits are empty. Use the existing reject-list
    # metadata to accept exactly the two observed valid-key outcomes, without changing shared probe
    # behavior or the recurring health-check schema.
    probe_reject_statuses=tuple(
        status for status in range(100, 600) if status not in (200, 402)
    ),
)


# Alpha Vantage is DELIBERATELY absent. Its API serves real quote data to a garbage key (bogus
# key -> HTTP 200 with the IBM quote; even premium endpoints answer 200 with an upsell note), so a
# pasted key can never be validated at connect - the ScrapeCreators rule:
# never ship a key provider whose key cannot be checked. Its fx.yaml shared-plan pilot rate is
# unaffected (platform-tier serving uses OUR OWN subscribed key, which needs no connect verify).

SPYFU = OAuthProvider(
    service="spyfu",
    display_name="SpyFu",
    auth_kind="key",
    token_label="Secret key",
    token_placeholder="your SpyFu secret key",
    token_location="query",  # ?api_key=<SecretKey> (the secret alone; API id not needed for this form)
    token_param="api_key",
    token_format="{secret}",
    setup_url="https://www.spyfu.com/account/api",
    setup_action_label="Get your SpyFu API key",
    setup_steps=("Open SpyFu Account settings → API.", "Copy your Secret Key."),
    # The SpyFu dashboard shows THREE credentials (API ID, Secret Key, Base64 Key); only the short
    # Secret Key works here, so the note has to name the other two or users paste them and get a 401.
    setup_note="Paste ONLY the short Secret Key (e.g. DR…) — not the API ID and not the Base64 key.",
    auth_uri="", token_uri="",
    scopes={},
    client_id_setting="", client_secret_setting="",
    category="Advertising",
    summary="Competitor search-ad keywords, estimated ad spend and PPC history.",
    base_url="https://api.spyfu.com",
    docs_url="https://developer.spyfu.com/",
    probe_path="/apis/domain_stats_api/v2/getAllDomainStats?domain=spyfu.com",
)

APIFY = OAuthProvider(
    service="apify",
    display_name="Apify",
    auth_kind="key",
    token_label="API token",
    token_placeholder="your Apify API token",
    token_header="Authorization",
    token_format="Bearer {secret}",
    setup_url="https://console.apify.com/settings/integrations",
    setup_action_label="Get your Apify API token",
    setup_steps=("Open Apify Console → Settings → Integrations.", "Copy your API token."),
    auth_uri="", token_uri="",
    scopes={},
    client_id_setting="", client_secret_setting="",
    category="Advertising",
    summary="Run Facebook and TikTok ad-library scraper actors for ad creatives and targeting.",
    base_url="https://api.apify.com/v2",
    docs_url="https://docs.apify.com/api/v2",
    probe_path="/users/me",  # free; 401 on bad token
)

META_AD_LIBRARY = OAuthProvider(
    service="meta-ad-library",
    display_name="Meta Ad Library",
    auth_kind="key",
    token_label="Access token",
    token_placeholder="your Meta ad-library access token",
    token_location="query",
    token_param="access_token",
    token_format="{secret}",
    setup_url="https://www.facebook.com/ads/library/api/",
    setup_action_label="Set up Meta Ad Library API access",
    setup_steps=(
        "Confirm your identity at facebook.com/ID (upload a government ID; 1–3 days).",
        "Create a Meta app and generate an access token.",
    ),
    setup_note="Official free competitive ad data; requires one-time Meta identity verification.",
    auth_uri="", token_uri="",
    scopes={},
    client_id_setting="", client_secret_setting="",
    category="Advertising",
    summary="Official Meta ad library — anyone's live Facebook/Instagram ads and spend ranges.",
    base_url="https://graph.facebook.com/v21.0",
    docs_url="https://www.facebook.com/ads/library/api/",
    # Required params baked in (ad_reached_countries is a URL-encoded JSON array); access_token injected.
    probe_path='/ads_archive?search_terms=coffee&ad_reached_countries=%5B%22US%22%5D&limit=1&fields=id',
)

SERPAPI = OAuthProvider(
    service="serpapi",
    display_name="SerpApi",
    auth_kind="key",
    token_label="API key",
    token_placeholder="your SerpApi key",
    token_location="query",
    token_param="api_key",
    token_format="{secret}",
    setup_url="https://serpapi.com/manage-api-key",
    setup_action_label="Get your SerpApi key",
    setup_steps=("Sign in to SerpApi.", "Copy your API key from the dashboard."),
    auth_uri="", token_uri="",
    scopes={},
    client_id_setting="", client_secret_setting="",
    category="Advertising",
    summary="Google search, Shopping and paid-ad results from live SERPs.",
    base_url="https://serpapi.com",
    docs_url="https://serpapi.com/search-api",
    probe_path="/account",  # free account/plan snapshot; 401 on bad key
)

# These list as `configured: false` until treg holds each platform's client id/secret. Microsoft +
# Snapchat fit the existing OAuth machinery (Microsoft additionally needs the user's own developer
# token, like Google Ads). TikTok Ads is NON-STANDARD OAuth and needs oauth.py + binding work before
# it can actually run — it is a registry placeholder for now (see the comment on it).

MICROSOFT_ADS = OAuthProvider(
    service="microsoft-ads",
    display_name="Microsoft Advertising",
    auth_uri="https://login.microsoftonline.com/common/oauth2/v2.0/authorize",
    token_uri="https://login.microsoftonline.com/common/oauth2/v2.0/token",
    # One combined read+write scope; offline_access buys a refresh token, openid the identity.
    scopes={"manage": ["https://ads.microsoft.com/msads.manage", "offline_access", "openid"]},
    # Microsoft reports access-token scopes separately from the ID and refresh token requests.
    consent_only_scopes=("openid", "offline_access"),
    client_id_setting="microsoft_ads_client_id",
    client_secret_setting="microsoft_ads_client_secret",
    category="Advertising",
    summary="Run and report on your Microsoft (Bing) search-ad campaigns.",
    base_url="https://campaign.api.bingads.microsoft.com/CampaignManagement/v13",
    docs_url="https://learn.microsoft.com/en-us/advertising/guides/get-started",
    token_endpoint_auth_method="client_secret_post",
    auth_params={},  # Microsoft identity v2.0; don't send Google's access_type/prompt
    # Bing REST needs a DeveloperToken header on every call besides the OAuth bearer — issued
    # instantly for first-party use, so the user supplies it (like Google Ads' developer token).
    extra_credential_note=(
        "Microsoft Advertising needs a developer token (issued instantly in the Microsoft Advertising "
        "Developer Portal). Add it under Secrets and bind it as a DeveloperToken header."
    ),
    extra_credential_label="Developer token",
    extra_credential_header="DeveloperToken",
)

SNAPCHAT_ADS = OAuthProvider(
    service="snapchat-ads",
    display_name="Snapchat Ads",
    auth_uri="https://accounts.snapchat.com/login/oauth2/authorize",
    token_uri="https://accounts.snapchat.com/login/oauth2/access_token",
    scopes={"manage": ["snapchat-marketing-api"]},
    client_id_setting="snapchat_ads_client_id",
    client_secret_setting="snapchat_ads_client_secret",
    category="Advertising",
    summary="Run and report on your Snapchat ad campaigns.",
    base_url="https://adsapi.snapchat.com/v1",
    docs_url="https://developers.snap.com/marketing-api/Ads-API/authentication",
    token_endpoint_auth_method="client_secret_post",
    auth_params={},
    probe_path="/me",  # cheap token check once configured; auto-provisions a Bearer tool
)

# TikTok Ads is NON-STANDARD OAuth: the token exchange uses app_id/secret + auth_code in a JSON body
# and returns a {"code":0,"data":{...}} envelope, and API calls authenticate with an `Access-Token`
# header (NOT `Authorization: Bearer`). oauth.py (standard code/grant_type exchange) and the Bearer
# auto-provision binding do NOT handle this yet, so this entry cannot be configured to work until that
# code is added. Kept as a placeholder so the platform is visible on the shelf. See notes.
TIKTOK_ADS = OAuthProvider(
    service="tiktok-ads",
    display_name="TikTok Ads",
    auth_uri="https://business-api.tiktok.com/portal/auth",
    token_uri="https://business-api.tiktok.com/open_api/v1.3/oauth2/access_token/",
    scopes={"manage": ["ads.management"]},  # nominal; TikTok's real scopes are numeric ids set in the portal
    client_id_setting="tiktok_ads_client_id",
    client_secret_setting="tiktok_ads_client_secret",
    category="Advertising",
    summary="Run and report on your TikTok ad campaigns.",
    base_url="https://business-api.tiktok.com/open_api/v1.3",
    docs_url="https://business-api.tiktok.com/portal/docs",
    token_endpoint_auth_method="client_secret_post",
    client_id_param="app_id",  # TikTok spells the client id "app_id"
    auth_params={},
)

PINTEREST_ADS = OAuthProvider(
    service="pinterest-ads",
    display_name="Pinterest Ads",
    auth_uri="https://www.pinterest.com/oauth/",
    token_uri="https://api.pinterest.com/v5/oauth/token",
    scopes={
        "read": ["ads:read", "user_accounts:read"],
        "manage": ["ads:read", "ads:write", "user_accounts:read"],
    },
    client_id_setting="pinterest_client_id",
    client_secret_setting="pinterest_client_secret",
    category="Advertising",
    summary="Run and report on your Pinterest ad campaigns.",
    base_url="https://api.pinterest.com/v5",
    docs_url="https://developers.pinterest.com/docs/api/v5/",
    token_endpoint_auth_method="client_secret_basic",  # Pinterest posts Basic client auth
    auth_params={},
    probe_path="/user_account",  # cheap token check once configured; auto-provisions a Bearer tool
)

CORPOAPI = OAuthProvider(
    service="corpoapi",
    display_name="Corpo API",
    auth_kind="key",
    token_label="API key",
    token_placeholder="your Corpo API key (ck_live_...)",
    # The key rides in X-API-Key (Authorization: Bearer is accepted too); the header keeps it out of
    # logged URLs.
    token_header="X-API-Key",
    token_format="{secret}",
    setup_url="https://corpoapi.com/app/signup",
    setup_action_label="Get your Corpo API key",
    setup_steps=(
        "Sign up at corpoapi.com. New accounts get 100 free paid calls, no card.",
        "Open API keys in the dashboard and create a key.",
        "Copy the key (ck_live_...) and paste it here.",
    ),
    setup_note=(
        "Company records, officers, owners, documents, financials, verification and VAT checks are "
        "$0.05 per paid call; search, coverage and the usage check are free."
    ),
    auth_uri="", token_uri="",
    scopes={},
    client_id_setting="", client_secret_setting="",
    category="Enrichment",
    summary=(
        "Company data from official business registers in 86 jurisdictions: search, register "
        "record, officers, shareholders and UBOs, filings, financials, KYB verification and EU VAT."
    ),
    base_url="https://api.corpoapi.com",
    docs_url="https://docs.corpoapi.com",
    # /v1/usage is free and needs auth. Checked 2026-11-03: a valid key gets 200 with the account's
    # usage totals; "ck_live_" plus 32 zeros and "garbage" both get HTTP 401 application/problem+json
    # with code "invalid_api_key"; no key gets 401 "missing_api_key".
    probe_path="/v1/usage",
)


ASHBY = OAuthProvider(
    service="ashby",
    display_name="Ashby job boards",
    auth_kind="public",
    auth_uri="", token_uri="",
    scopes={},
    client_id_setting="", client_secret_setting="",
    category="Jobs data",
    summary="Every open job on a company's Ashby job board, with full descriptions and posted pay.",
    base_url="https://api.ashbyhq.com",
    docs_url="https://developers.ashbyhq.com/docs/public-job-posting-api",
)


WORKABLE = OAuthProvider(
    service="workable",
    display_name="Workable",
    auth_kind="public",
    auth_uri="", token_uri="",
    scopes={},
    client_id_setting="", client_secret_setting="",
    category="Jobs data",
    summary="List a company's open jobs from its Workable careers page, with descriptions. Free, no key.",
    # Workable documents www.workable.com/api/accounts/{subdomain}; that answers 302 to this host,
    # and the relay never follows redirects, so the catalog targets the redirect's host directly.
    base_url="https://apply.workable.com",
    docs_url="https://workable.readme.io/reference/jobs-1",
)


SMARTRECRUITERS = OAuthProvider(
    service="smartrecruiters",
    display_name="SmartRecruiters",
    auth_kind="public",
    auth_uri="", token_uri="",
    scopes={},
    client_id_setting="", client_secret_setting="",
    category="Jobs data",
    summary="Open job postings from employers hiring on SmartRecruiters: search one company's board and read full job ads. Free, no key.",
    base_url="https://api.smartrecruiters.com",
    docs_url="https://developers.smartrecruiters.com/docs/posting-api",
)


HIREBASE = OAuthProvider(
    service="hirebase",
    display_name="Hirebase",
    auth_kind="key",
    token_label="API key",
    token_placeholder="hb_...",
    # The key rides in x-api-key; the header keeps it out of logged URLs.
    token_header="x-api-key",
    token_format="{secret}",
    setup_url="https://www.hirebase.org/signup",
    setup_action_label="Get your Hirebase API key",
    setup_steps=(
        "Create an account at hirebase.org/signup.",
        "Copy your key from Profile, then API Key (it starts with hb_).",
        "The Free plan includes 500 jobs, 50 companies, 25 insights and 3 salary benchmarks a month; paid plans raise them.",
    ),
    setup_note="Billed per job or company returned from a monthly allowance; insights and salary benchmarks are counted per call. A company's tech stack counts as one company. An empty job or company page is free; an insights call is counted even when it finds nothing.",
    auth_uri="", token_uri="",
    scopes={},
    client_id_setting="", client_secret_setting="",
    category="Jobs data",
    summary="Search fresh job postings read from employers' own career pages, match jobs to a candidate profile, list a company's open jobs, find companies by the technologies they use, read a company's tech stack and get salary percentiles for a role and place.",
    base_url="https://api.hirebase.org/v2",
    docs_url="https://www.hirebase.org/docs",
    probe_path="/billing/usage/summary",  # free; a bad key gets HTTP 401 {"detail": "Invalid API key"}
)


# Lever's Postings API serves every published posting without a key. The API key Lever documents
# applies only to the application POST, which is not listed.
LEVER = OAuthProvider(
    service="lever",
    display_name="Lever",
    auth_kind="public",
    auth_uri="", token_uri="",
    scopes={},
    client_id_setting="", client_secret_setting="",
    category="Jobs data",
    summary="List a company's open jobs on its Lever careers site, with full descriptions, or read one posting.",
    base_url="https://api.lever.co",
    catalog_targets=(CatalogTarget(host="api.eu.lever.co", base_url="https://api.eu.lever.co"),),
    docs_url="https://github.com/lever/postings-api",
)

LEEWOU = OAuthProvider(
    service="leewou",
    display_name="Leewou",
    auth_kind="key",
    token_label="API key",
    token_placeholder="your Leewou API key (lw_live_…)",
    # `Authorization: Bearer <key>`; keys in a URL are refused.
    token_header="Authorization",
    token_format="Bearer {secret}",
    setup_url="https://app.leewou.com/settings/api/keys",
    setup_action_label="Get your Leewou API key",
    setup_steps=(
        "Sign up at leewou.com and open Settings, then API, then Keys.",
        "Create a key and copy it (it is shown once). A workspace's first key comes with 1,000 free credits.",
    ),
    setup_note=(
        "Credits are spent only when data comes back: search 1 per creator returned, profile 3, "
        "full report 80 (the same creator is free again for 30 days), contacts 20 when anything is found, "
        "a post or a page of its comments 2, a transcript 4. Filter values and the credit check are free."
    ),
    auth_uri="", token_uri="",
    scopes={},
    client_id_setting="", client_secret_setting="",
    category="Enrichment",
    summary="Find Instagram, TikTok and YouTube creators by niche and audience demographics, then get audience reports, contacts, posts and transcripts.",
    base_url="https://api.leewou.com/v1",
    docs_url="https://api.leewou.com/docs",
    # Free; a made-up key answers 401 {"error": {"code": "invalid_api_key", ...}}, a missing one 401 missing_api_key.
    probe_path="/account/credits",
)

UPSPRING = OAuthProvider(
    service="upspring",
    display_name="Upspring",
    auth_kind="key",
    token_label="API key",
    token_placeholder="your Upspring API key (upk_…)",
    token_header="Authorization",
    token_format="Bearer {secret}",
    setup_url="https://app.upspring.ai",
    setup_action_label="Get your Upspring API key",
    setup_steps=(
        "Sign up or sign in at app.upspring.ai. A REST key is issued in seconds, with no sales call.",
        "Copy the key that starts with upk_.",
    ),
    setup_note=(
        "Self-serve: anyone can register at app.upspring.ai and get a token immediately. "
        "Upspring plans bill in credits: 1 credit for lists and searches, 3 for one ad or landing page, 5 for an advertiser brief, resolve or compare. "
        "The key check on GET /v1/docs is unmetered. An invalid key returns 401 public-api-invalid-key."
    ),
    auth_uri="", token_uri="",
    scopes={},
    client_id_setting="", client_secret_setting="",
    category="Advertising",
    summary="Live ads and advertiser intelligence across 15M+ domains, with spend and traffic tiers.",
    base_url="https://public-api.upspring.ai",
    docs_url="https://public-api.upspring.ai/v1/docs/ui",
    probe_path="/v1/docs",  # auth required, unmetered; invalid key: 401 public-api-invalid-key
)

TASTELABS = OAuthProvider(
    service="tastelabs",
    display_name="Taste Labs",
    auth_kind="key",
    token_label="API key",
    token_placeholder="your Taste Labs API key (taste_…)",
    token_header="X-API-Key",
    token_format="{secret}",
    setup_url="https://engine.tastelabs.com/app/api-keys",
    setup_action_label="Get your Taste Labs API key",
    setup_steps=(
        "Sign up at engine.tastelabs.com. A new account starts with 200 free credits.",
        "Open API keys in the dashboard and create a key. Keys start with taste_.",
    ),
    setup_note=(
        "Taste Labs bills in credits: 1 for a search, 20 for an extraction, 10 or 30 for a "
        "brand adherence check. A failed job and an empty search are refunded. Account and job reads "
        "are free."
    ),
    auth_uri="", token_uri="",
    scopes={},
    client_id_setting="", client_secret_setting="",
    category="Research & public data",
    summary="Search curated design inspiration, extract a site's design system and check a page "
            "against a brand.",
    base_url="https://api.tastelabs.com",
    docs_url="https://docs.tastelabs.com",
    probe_path="/v2/account",  # free; an invalid key gets 401 UNAUTHORIZED
)

REGISTRY: dict[str, OAuthProvider] = {
    p.service: p
    for p in (
        GOOGLE_SEARCH_CONSOLE, GOOGLE_ANALYTICS, GOOGLE_BUSINESS_PROFILE, GOOGLE_TAG_MANAGER,
        GOOGLE_ADS, YOUTUBE,
        LINKEDIN, POSTIZ, MULTIGROUPPOSTER, SLACK, X, TIKTOK, FACEBOOK, INSTAGRAM, META_ADS,
        # API-key providers
        AIRSCALE, ANYAPI, APOLLO, PDL, THESWARM, AKTA, HUNTER, MOBIUSENGINE_JOBS, GREENHOUSE, SUMBLE, MOLTSETS, OPENMART, HARVESTAPI, FETCHINIO, SIXTYFOUR, LEADOCEAN, BLITZAPI, DROPLEADS, ASHBY, WORKABLE, SMARTRECRUITERS, HIREBASE, LEVER,
        QUICKENRICH, PROSPEO, AIARK, WIZA, LIMADATA, GETLEADSIO, SCRUBBY, ZEROBOUNCE, DATAGMA,
        TRYKITT, CONTACTOUT, CONTACTOUT_HASHED, MILLIONVERIFIER, ORBISEARCH, BOUNCEBAN, CRUNCHBASE, MINIMAX, FISHAUDIO,
        OPENROUTER, NAREV,
        TYPESAFE,
        REPLICATE,
        REAPI, PIAPI, GOOGLE_AI, TINYFISH,
        TIKHUB, GETXAPI, BRIGHTDATA, SEMRUSH, JUSTONEAPI, EVERYINFRA,
        SCRAPECREATORS, VIRLOAI, UNLIMITEDSCRAPERS,
        # SEO API-key providers
        DATAFORSEO, SERANKING, MOZ, MAJESTIC, SERPSTAT, EXA, SEARCH1API, TAVILY, OCTEN, LINKUP, PARALLEL, YOU, VALYU, KEENABLE, OLOSTEP, FIRECRAWL, CRAWL4AI, SPIDERCLOUD, PERPLEXITY,
        SCRAPEGRAPHAI, SERPER, SEARCHAPI, BRAVESEARCH, TASTELABS, LITESCRAPE, CLORO, QUERYINGAI, LOCALFALCON,
        # more Enrichment API-key providers
        LUSHA, CORESIGNAL, DIFFBOT, THECOMPANIESAPI, LEADMAGIC, ENRICHLAYER, FIBER_AI, CRUSTDATA, THEIRSTACK, JOBSPIPE, AVIATO,
        COMPANYENRICH, FUNDABLE, CORPOAPI, OCEANIO, ADYNTEL, TOMBA, TRESTLEIQ, HLRLOOKUP, FORAGER, PREDICTLEADS, BLOOMBERRY, FINDYMAIL, MILLIONPHONES, DESCOVO, DATALEGION, UPCELL, SURFE, ANYMAILFINDER, ENROW, FILTRAT, FILTRAT_FINDER, DROPCONTACT, BRANDDEV, ICYPEAS, LEADSFORGE, MAPSDATA, FIRMABLE,
        INFLUENCERSCLUB, LEEWOU, VILLAGE,
        # Places: intent-scored local search
        ATLY,
        # US law
        VAQUILL,
        # Market data API-key providers
        COINGECKO, POLYGON, FINNHUB, TWELVEDATA, FMP, EODHD, MARKETSTACK, TIINGO,
        FINANCIALDATASETS,
        # Advertising: API-key ad intelligence + unconfigured OAuth ad platforms
        SPYFU, APIFY, META_AD_LIBRARY, SERPAPI, DANSUGC, UPSPRING,
        MICROSOFT_ADS, SNAPCHAT_ADS, TIKTOK_ADS, PINTEREST_ADS,
        # Phone numbers, calls and text messages for agents
        AGENTLINE, COMPUTESDK,
    )
}


# Shelf order in the marketplace. Anything carrying a category not named here sorts last, so a
# provider added without one is visible rather than lost between the shelves.
CATEGORY_ORDER = ("AI generation", "SEO", "Advertising", "Social media", "Enrichment",
                  "Market data", "Research & public data", "Jobs data", "Community", "Other")


def get(service: str) -> OAuthProvider | None:
    return REGISTRY.get(service)


def is_paused(service: str | None) -> bool:
    """Whether this deployment has paused `service` (TREG_PAUSED_PROVIDERS). A paused provider is
    hidden from search and connect and refused at call time; its connections are kept untouched."""
    return bool(service) and service.strip().lower() in get_settings().paused_providers_set


def paused_message(service: str) -> str:
    provider = REGISTRY.get(service)
    return get_settings().paused_provider_message(
        service, provider.display_name if provider else service)


def paused_listing() -> dict[str, dict]:
    """Every paused provider with its name and message, for the dashboard (`/meta`): `listing()`
    leaves them out, and a page reached by a link or a catalog row still has to say why."""
    return {service: {"display_name": getattr(REGISTRY.get(service), "display_name", service),
                      "message": paused_message(service)}
            for service in sorted(get_settings().paused_providers_set)}


def paused_detail(service: str, endpoint_id: str | None = None) -> dict:
    """The typed body every paused refusal carries: calls, connects and catalog_get alike."""
    return {"error": "provider_paused", "provider": service,
            **({"endpoint_id": endpoint_id} if endpoint_id else {}),
            "message": paused_message(service)}


def legacy_aliases(url: str) -> list[str]:
    """The same call on each legacy base of the provider that serves `url` (empty for most). A
    deny rule a team wrote against the old host still covers calls on the new one."""
    for provider in REGISTRY.values():
        if provider.legacy_base_urls:
            if len(urls := provider.tool_lookup_urls(url)) > 1:
                return urls[1:]
    return []


def _app_name(profile: OAuthProvider) -> str:
    return profile.client_id_setting.removesuffix("_client_id")


def credentials(provider: OAuthProvider, host: str = "") -> tuple[str, str]:
    """treg's own client id/secret for this provider, or the app `oauth_host_apps` sets for `host`.
    Raises if the deployment hasn't set them — a provider without credentials is listed as
    unconfigured rather than failing mid-consent."""
    s = get_settings()
    if override := s.oauth_host_apps.get(host, {}).get(_app_name(provider)):
        return override["client_id"], override["client_secret"]
    client_id = getattr(s, provider.client_id_setting, "") or ""
    client_secret = getattr(s, provider.client_secret_setting, "") or ""
    if not (client_id and client_secret):
        raise ValueError(
            f"{provider.service} is not configured on this server "
            f"(set TREG_{provider.client_id_setting.upper()} and "
            f"TREG_{provider.client_secret_setting.upper()})"
        )
    return client_id, client_secret


def platform_refresh_blob(service: str, method: str, blob: dict) -> dict | None:
    """The blob to refresh one of treg's own connections with: the current client secret, sent only
    to the provider's own token endpoint. None when the connection is not one of treg's apps, or when
    its refresh sends no client secret."""
    provider = REGISTRY.get(service or "")
    if provider is None or not blob.get("refresh_include_client", True):
        return None
    try:
        profile = provider.profile_for_authorization(method or "")
    except ValueError:
        return None
    if not (profile.client_id_setting and profile.client_secret_setting and profile.token_uri):
        return None
    if not (client_secret := _app_secret(profile, str(blob.get("client_id") or ""))):
        return None
    return {**blob, "client_secret": client_secret, "token_uri": profile.token_uri}


def _app_secret(profile: OAuthProvider, client_id: str) -> str:
    """The secret of treg's own app `client_id`: the configured one or a host override's."""
    if not client_id:
        return ""
    s = get_settings()
    apps = [(getattr(s, profile.client_id_setting, "") or "", getattr(s, profile.client_secret_setting, "") or "")]
    apps += [(o["client_id"], o["client_secret"]) for host_apps in s.oauth_host_apps.values()
             if (o := host_apps.get(_app_name(profile)))]
    return next((secret for cid, secret in apps if cid == client_id and secret), "")


def appsecret_proof(profile: OAuthProvider, client_id: str, token: str, url: str) -> str | None:
    """Meta's `appsecret_proof` for `token`, or None when none is owed.

    Only for a profile that declares it, a token issued to treg's own configured app (a team's own
    app keeps its own rules), and a request to that profile's own API hosts, so a blob or custom tool
    a team controls can never have a proof computed for another destination.
    """
    if not (profile.appsecret_proof and client_id and token):
        return None
    hosts = {urlsplit(profile.base_url).hostname, urlsplit(profile.discovery_base).hostname}
    if (urlsplit(str(url)).hostname or "").lower() not in hosts:
        return None
    if not (app_secret := _app_secret(profile, client_id)):
        return None
    return hmac.new(app_secret.encode(), token.encode(), hashlib.sha256).hexdigest()


def connection_appsecret_proof(secret, binding: dict, raw: str, url: str) -> str | None:
    """`appsecret_proof()` for the token an OAuth `binding` injects from `secret` (decrypted `raw`)."""
    provider = REGISTRY.get(secret.provider or "")
    if provider is None or secret.kind != "oauth" or binding.get("injector") != "oauth":
        return None
    try:
        profile = provider.profile_for_authorization(secret.authorization_method or "")
        blob = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(blob, dict):
        return None
    token = blob.get(binding.get("secret_field") or "access_token")
    return appsecret_proof(profile, str(blob.get("client_id") or ""),
                           token if isinstance(token, str) else "", url)


def is_configured(provider: OAuthProvider) -> bool:
    """Whether THIS deployment can offer the provider. A pasted-secret provider (bot token or API
    key) needs nothing from us — the user brings their own — so it is always offerable."""
    if provider.authorization_methods:
        return any(
            is_configured(provider.profile_for_authorization(method.name))
            for method in provider.authorization_methods
        )
    if provider.uses_pasted_secret:
        return True
    try:
        credentials(provider)
    except ValueError:
        return False
    return True


# Plain English for every scope we request. The raw string is what the provider returns and what
# the consent screen shows in fine print; this is what a human needs to decide whether to grant it.
# Keyed by the scope alone — safe today because no two providers request the same string with
# different meanings, and the OIDC ones (openid/profile/email) mean the same thing everywhere.
# `test_every_requested_scope_has_a_label` fails if a provider adds a scope and forgets the copy.
SCOPE_LABELS: dict[str, str] = {
    # Google — Search Console
    "https://www.googleapis.com/auth/webmasters.readonly":
        "See your verified sites, search performance, indexing status and sitemaps",
    "https://www.googleapis.com/auth/webmasters":
        "Submit and delete sitemaps, and manage your sites",
    # Google — Analytics / Ads / Business Profile
    "https://www.googleapis.com/auth/analytics.readonly":
        "Read your Analytics properties and run reports",
    "https://www.googleapis.com/auth/business.manage":
        "Manage your business listings, reviews and posts",
    "https://www.googleapis.com/auth/adwords":
        "Read campaigns, spend and performance, and manage campaigns",
    # Google — Tag Manager
    "https://www.googleapis.com/auth/tagmanager.readonly":
        "View your Tag Manager accounts, containers, workspaces and configuration",
    "https://www.googleapis.com/auth/tagmanager.edit.containers":
        "Create and change tags, triggers, variables and other workspace configuration",
    "https://www.googleapis.com/auth/tagmanager.edit.containerversions":
        "Create and manage Tag Manager container versions",
    "https://www.googleapis.com/auth/tagmanager.publish":
        "Publish Tag Manager container versions to your sites and apps",
    # Google — YouTube
    "https://www.googleapis.com/auth/youtube.readonly":
        "See your channel, videos and playlists",
    "https://www.googleapis.com/auth/yt-analytics.readonly":
        "Read your channel's views, watch time and revenue reports",
    "https://www.googleapis.com/auth/youtube.upload": "Upload videos to your channel",
    "https://www.googleapis.com/auth/youtube": "Manage your channel, videos and playlists",
    "https://www.googleapis.com/auth/youtube.force-ssl":
        "Manage your videos, comments and captions",
    # LinkedIn
    "openid": "Confirm who you are",
    "profile": "See your name and profile picture",
    "email": "See your email address",
    "w_member_social": "Post, comment and react as you",
    # X
    "dm.read": "Read your direct messages",
    "dm.write": "Send and manage direct messages",
    "tweet.read": "Read posts and timelines",
    "users.read": "See profiles, including your own",
    "offline.access": "Stay connected without asking you to sign in again",
    "tweet.write": "Post, reply and delete as you",
    "media.write": "Upload pictures and videos for your posts",
    "bookmark.read": "See your bookmarks and bookmark folders",
    "bookmark.write": "Add and remove your bookmarks and create bookmark folders",
    # TikTok
    "user.info.basic": "See your account's basic profile",
    "user.info.profile": "See your display name, bio and avatar",
    "user.info.stats": "See your follower, like and video counts",
    "video.list": "List your published videos",
    "video.upload": "Upload videos to your account as drafts",
    "video.publish": "Publish videos directly to your account",
    # Meta — Facebook Pages
    "pages_show_list": "See which Pages you manage",
    "pages_read_engagement": "Read your Pages' posts, comments and reactions",
    "read_insights": "Read your Pages' reach and engagement insights",
    "pages_manage_posts": "Create, edit and delete posts on your Pages",
    "pages_manage_engagement": "Reply to and moderate comments on your Pages' posts",
    "pages_read_user_content": "Read what visitors post on your Pages",
    "pages_manage_metadata": "Manage your Pages' settings and event subscriptions",
    "pages_messaging": "Read and reply to your Pages' Messenger conversations",
    "publish_video": "Upload videos to your Pages",
    "leads_retrieval": "Retrieve leads from your Pages' instant forms",
    "pages_manage_ads": "Manage ads run by your Pages",
    "catalog_management": "Create and update your product catalogs",
    # Meta — Instagram
    "instagram_basic": "See your Instagram account, media and comments",
    "instagram_manage_insights": "Read your Instagram reach and engagement insights",
    "instagram_content_publish": "Publish posts to your Instagram account",
    "instagram_manage_comments": "Reply to, hide and delete comments on your Instagram posts",
    "instagram_manage_messages": "Read and reply to your Instagram direct messages",
    "instagram_shopping_tag_products": "Use products from the catalog linked to your Instagram account",
    # Meta — direct Instagram Login
    "instagram_business_basic": "See your Instagram Professional account, media and comments",
    "instagram_business_manage_insights": "Read your Instagram reach and engagement insights",
    "instagram_business_content_publish": "Publish posts to your Instagram Professional account",
    "instagram_business_manage_comments": "Reply to, hide and delete comments on your Instagram posts",
    "instagram_business_manage_messages": "Read and reply to your Instagram direct messages",
    # Meta — Ads
    "ads_read": "Read your ad accounts, campaigns and performance",
    "business_management": "See the businesses and ad accounts you have access to",
    "ads_management": "Create and change campaigns, ad sets and ads",
    # Microsoft Advertising
    "https://ads.microsoft.com/msads.manage": "Manage your Microsoft Advertising campaigns and reports",
    "offline_access": "Stay connected without asking you to sign in again",
    # Snapchat Ads
    "snapchat-marketing-api": "Manage your Snapchat ad campaigns and reporting",
    # TikTok Ads (nominal — real scopes are numeric ids configured in the TikTok portal)
    "ads.management": "Manage your TikTok ad campaigns and reporting",
    # Pinterest Ads
    "ads:read": "Read your ad accounts, campaigns and performance",
    "ads:write": "Create and change your ad campaigns",
    "user_accounts:read": "See which ad accounts you have access to",
}


def scope_label(scope: str) -> str:
    """Plain English for a scope, falling back to the raw string.

    Falling back rather than raising matters: a provider can grant a scope we never asked for
    (Slack adds implied ones), and a connection page that 500s because of unfamiliar copy would be
    a far worse failure than showing the raw string for one line.
    """
    return SCOPE_LABELS.get(scope, scope)


def review_pending_scopes(provider: OAuthProvider | None, granted: list[str]) -> list[str]:
    """Granted scopes the provider still refuses because treg's app review is pending."""
    if provider is None:
        return []
    return connection_authorization.review_pending_scopes(
        provider.review_scopes, granted, get_settings().oauth_review_pending_set,
    )


def review_pending_note(provider: OAuthProvider, scopes: list[str]) -> str:
    """The connection's note: these granted scopes wait for the provider's review of treg's app."""
    reviewer = provider.app_reviewer or provider.display_name
    return (
        f"Pending {reviewer} App Review: {provider.display_name} refuses {', '.join(scopes)} "
        "for accounts without a role on treg's app until the review is approved. Reconnecting "
        "does not change this."
    )


def review_refusal_note(provider: OAuthProvider, scopes: list[str]) -> str:
    """A refused call's note. The refusal code is also the provider's general permission error,
    so it says what may be the reason, not what is."""
    reviewer = provider.app_reviewer or provider.display_name
    return (
        f"This may be because {reviewer} has not yet approved {', '.join(scopes)} for treg's "
        "app; if the call needs one of these, reconnecting will not help."
    )


def review_refusal_scopes(
    provider: OAuthProvider | None, granted: list[str], body: object,
    endpoint: dict | None = None, stored_method: str = "",
) -> list[str]:
    """Review-pending scopes behind a provider error body that says the app lacks a permission.

    When the catalog declares the called endpoint's scopes, only those are named, and none when
    the endpoint needs no pending scope."""
    if provider is None:
        return []
    path, codes = provider.review_refusal
    if not connection_authorization.is_review_refusal(path, codes, body):
        return []
    pending = review_pending_scopes(provider, granted)
    if not endpoint or not endpoint.get("required_scopes"):
        return pending
    method_name = provider.authorization_method_name(stored_method)
    method = next((m for m in provider.authorization_methods if m.name == method_name), None)
    needed = set(connection_authorization.required_scopes(endpoint, method))
    return [scope for scope in pending if scope in needed]


def listing() -> list[dict]:
    """Every known provider, flagged with whether this deployment can actually run its flow."""
    pending_reviews = get_settings().oauth_review_pending_set

    def method_listing(provider: OAuthProvider, method: OAuthAuthorizationMethod) -> dict:
        labels, intros, details = connection_authorization.capability_presentation(
            method, pending_reviews,
        )
        return {
            "name": method.name,
            "display_name": method.display_name,
            "in_review": bool(method.review_key and method.review_key in pending_reviews),
            "capabilities_in_review": [
                capability
                for key, capability, _fallback in method.review_capability_rollouts
                if key in pending_reviews
            ],
            "capabilities": list(connection_authorization.connect_capabilities(
                method, pending_reviews,
            )),
            "description": connection_authorization.description(method, pending_reviews),
            "connect_capability": connection_authorization.method_connect_capability(
                provider, method, pending_reviews,
            ),
            "action_label": method.action_label,
            "missing_message": method.missing_message,
            "capability_intros": intros,
            "capability_details": details,
            "capability_labels": labels,
            "capability_help": {
                capability: connection_authorization.capability_help(
                    method, capability, pending_reviews,
                )
                for capability in method.capabilities
            },
            "capability_action_labels": dict(method.capability_action_labels),
            "configured": is_configured(provider.profile_for_authorization(method.name)),
            "consent_notice": provider.profile_for_authorization(method.name).consent_notice,
        }

    return [
        {
            "service": p.service,
            "display_name": p.display_name,
            "category": p.category,
            "summary": p.summary,
            # capability -> the scopes it needs, each already in plain English, so the marketplace
            # can show what a Connect will ask for BEFORE the user is bounced to a consent screen.
            "scope_detail": {
                cap: [{"scope": sc, "label": scope_label(sc)} for sc in scopes]
                for cap, scopes in sorted(p.scopes.items())
            },
            "capabilities": p.capabilities,
            "permission_capabilities": list(
                connection_authorization.permission_capabilities(p, pending_reviews)
            ),
            "default_capability": p.default_capability,
            "connect_default_capability": p.connect_default_capability,
            "resource_label": p.resource_label,
            "resource_plural": p.resource_plural,
            "supports_discovery": p.supports_discovery,
            "has_identity": p.has_identity,
            "auth_kind": p.auth_kind,
            # whether this server serves the provider's keyless rows (its allow-list)
            "enabled": get_settings().platform_provider_enabled(p.service),
            "token_label": p.token_label,
            "token_placeholder": p.token_placeholder,
            "setup_url": p.setup_url,
            "setup_action_label": p.setup_action_label,
            "setup_steps": list(p.setup_steps),
            "setup_note": p.setup_note,
            "probe_cost_micro": p.probe_cost_micro,
            "extra_credential_note": p.extra_credential_note,
            "extra_credential_label": p.extra_credential_label,
            "needs_extra_credential": p.needs_extra_credential,
            "base_url": p.base_url,
            "docs_url": p.docs_url,
            "consent_notice": p.consent_notice,
            "configured": is_configured(p),
            "authorization_methods": [method_listing(p, method) for method in p.authorization_methods],
            # Whether calls on this connection are metered from the team balance (the provider
            # bills treg's app per use), with the default rates — shown BEFORE consent, so nobody
            # connects an account without seeing the price. Off unless the deployment enables it.
            "metered": p.platform_billed and p.service in get_settings().oauth_billed_set,
            **({"billed_rates": {"read_per_result_usd": p.billed_read_usd,
                                 "write_per_call_usd": p.billed_write_usd,
                                 "write_with_link_usd": p.billed_write_link_usd}}
               if p.platform_billed and p.service in get_settings().oauth_billed_set else {}),
        }
        # Grouped first, alphabetical within a shelf — so the dashboard can render the shelves by
        # walking the list once instead of re-sorting what the registry already knows.
        for p in sorted(
            (p for p in REGISTRY.values() if not is_paused(p.service) and p.auth_kind != "public"),
            key=lambda p: (
                CATEGORY_ORDER.index(p.category) if p.category in CATEGORY_ORDER else len(CATEGORY_ORDER),
                p.display_name,
            ),
        )
    ]


# One authoritative builder for every caller.
def platform_bindings(provider, account: str | None = None, *, main_account: bool = False) -> list[dict]:
    """Tier 4's injection: the SAME header/param shape a pasted key of this provider gets
    (`_provider_bindings`), except the value is named rather than carried — `relay` reads
    `platform_setting` from settings at call time. That is the whole security model: treg's key is
    never written to a Secret row (unreadable by the tenant, unexportable by a local run, and
    `api.py`'s cross-org secret check would reject it anyway).

    `token_encode` is carried for HTTP Basic providers so the injector can ensure Base64 encoding,
    matching `_provider_bindings` for tiers 1/2. `account` names which of treg's accounts for the
    provider the relay injects (`application/call/keyslots.py`); the primary is the deployment's
    own fields and carries none. On a provider with team accounts each binding also carries
    `team_account`, and the relay injects the calling team's own key instead, unless the row is
    served by the main account (`main_account`)."""
    setting = platform_setting_name(provider.service)
    encode_attr = {"token_encode": provider.token_encode} if provider.token_encode else {}
    if provider.token_location in {"query", "json"}:
        bindings = [{"platform_setting": setting, "injector": "env", "location": provider.token_location,
                     "name": provider.token_param, "format": provider.token_format, **encode_attr}]
    else:
        bindings = [{"platform_setting": setting, "injector": "env", "location": "header",
                     "name": provider.token_header, "format": provider.token_format, **encode_attr}]
    # Keep tier 4 protocol-identical to BYOK. Required provider headers are constants, but they
    # still use the same platform setting reference so the normal binding validator and injector
    # own the whole shape. Crustdata's x-api-version pin is the first provider that needs this.
    source = {k: v for k, v in bindings[0].items()
              if k in ("platform_setting", "injector", "secret_field")}
    bindings.extend({**source, "location": "header", "name": name, "format": value}
                    for name, value in provider.required_headers)
    # A per-user credential PAIR (Tomba's key+secret headers) needs treg's own second half on
    # tier 4. platform_extra_setting is tier-4-only by design: extra_credential_setting would also
    # ride user connects, pairing a user's key with treg's secret — a pair the provider rejects.
    if provider.needs_extra_credential and provider.platform_extra_setting:
        bindings.append({"platform_setting": provider.platform_extra_setting, "injector": "env",
                         "location": provider.extra_credential_location,
                         "name": provider.extra_credential_name,
                         "format": "{secret}"})
    if account not in (None, PRIMARY_SLOT):
        bindings = [{**b, "account": f"{provider.service}/{account}"} for b in bindings]
    if provider.team_accounts and not main_account:
        bindings = [{**b, "team_account": provider.service} for b in bindings]
    return bindings
