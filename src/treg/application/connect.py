"""Credential connection workflows and transaction boundaries."""

import asyncio
from dataclasses import dataclass
import hashlib
from datetime import timedelta
import json
import logging
import re
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from sqlalchemy import func, or_, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

from .. import crypto, health, oauth_providers, ratestore
from ..config import get_settings
from ..domain.catalog import store as catalog_store
from ..domain.connections import authorization as connection_authorization
from ..domain.connections import end_users as end_user_rules
from ..domain.connections import refresh as connection_refresh
from ..domain.connections.oauth_flow import consent_url, is_loopback, pkce_challenge_hex
from ..domain.connections.team_secrets import select_team_secrets
from ..domain.governance.access import is_team_entry
from ..infra import credential_cipher
from ..infra.db import session_maker
from ..infra.oauth_exchange import HTTPXOAuthExchangePort
from ..infra.oauth_refresh import HTTPXOAuthRefreshPort
from ..infra.upstream.injectors import ensure_base64
from ..infra.upstream.ssrf import AddressLookupTimedOut
from ..models import EndUser, HubTool, Invite, Membership, Org, PendingOAuth, Secret, Tool, User
from ..timeutil import as_naive as _as_naive
from ..timeutil import utcnow_naive as _utcnow_naive


def _host_of(url: str) -> str:
    return urlsplit(url).netloc.lower()


async def _free_connection_name(base: str, org_id: int, db: AsyncSession) -> str:
    """First connection for a provider keeps the bare service name; later ones get -2, -3.

    The bare name matters: every skill and doc says `treg call google-search-console`, and a tool
    name is unique per org, so the first account must own it or all of that breaks. Suffixing only
    the extras means adding a second account can never change how the first one is called.
    """
    taken = set((await db.execute(
        select(Tool.name).where(Tool.org_id == org_id)
    )).scalars().all()) | set((await db.execute(
        select_team_secrets(Secret.name).where(Secret.org_id == org_id)
    )).scalars().all())
    if base not in taken:
        return base
    return next(f"{base}-{n}" for n in range(2, 1000) if f"{base}-{n}" not in taken)


def _provider_bindings(provider, secret: Secret) -> list[dict]:
    """The binding list that injects `secret` the way this registry provider authenticates.

    A pasted-secret provider's value is a plain string, not an oauth blob — injecting it with
    secret_field="access_token" would try to read a JSON field that isn't there. A key may ride in
    a header (default) or a query param (Semrush's ?key=…). A provider needing a second credential
    that TREG holds (Google Ads' developer token) gets it as a platform binding — read from settings
    at call time, never copied into the org's secrets.

    When a provider uses `token_encode="base64"` (HTTP Basic: DataForSEO, Moz, PredictLeads), the
    marketplace connect flow Base64-encodes at paste time (connect.test_api_credential). But a secret
    added via `treg secret add <provider>` bypasses that and stores raw `login:password`. The binding
    carries `token_encode` so the injector can detect and encode a raw value at call time, making both
    add paths produce the same Authorization header."""
    if provider.uses_pasted_secret:
        if provider.token_location in {"query", "json"}:
            bindings = [{
                "secret_id": secret.id, "injector": "env", "location": provider.token_location,
                "name": provider.token_param, "format": provider.token_format,
                **({"token_encode": provider.token_encode} if provider.token_encode else {}),
            }]
        else:
            bindings = [{
                "secret_id": secret.id, "injector": "env", "location": "header",
                "name": provider.token_header, "format": provider.token_format,
                **({"token_encode": provider.token_encode} if provider.token_encode else {}),
            }]
    else:
        bindings = [{
            "secret_id": secret.id, "injector": "oauth", "location": "header",
            "name": "Authorization", "format": "Bearer {secret}",
            "secret_field": _call_token_field(provider, secret),
        }]
    # A provider-required protocol header is a constant-format binding over the same encrypted
    # secret reference. `format` deliberately contains no {secret}: the existing injector stamps
    # the literal value after caller headers are copied, so a caller cannot accidentally select a
    # different API version. The relay remains provider-blind.
    source = {k: v for k, v in bindings[0].items()
              if k in ("secret_id", "platform_setting", "injector", "secret_field")}
    bindings.extend({**source, "location": "header", "name": name, "format": value}
                    for name, value in provider.required_headers)
    if provider.needs_extra_credential and provider.extra_credential_is_platform:
        bindings.append({
            "platform_setting": provider.extra_credential_setting, "injector": "env",
            "location": provider.extra_credential_location,
            "name": provider.extra_credential_name, "format": "{secret}",
        })
    return bindings


def _call_token_field(provider, secret: Secret) -> str:
    """The blob field a call injects. A derived resource token exists only once a resource is
    selected; until then the root token keeps the probe and the picker working."""
    if provider.resource_token_path and not secret.resource_ref:
        return "access_token"
    return provider.call_token_field


async def _autoprovision_provider_tool(
    provider, secret: Secret, pending: PendingOAuth, db: AsyncSession
) -> None:
    """Bind the freshly-connected credential to the provider's API as a callable tool.

    Named after the CONNECTION, not the provider — a tool name is unique per org, so two accounts
    on one provider need two tools. The first account's connection is named for the service, so it
    still gets the bare `google-search-console` every skill and doc refers to.

    Idempotent by (org, name): reconnecting rebinds the existing tool to the new credential rather
    than piling up duplicates."""
    tool_name = secret.name or provider.service
    existing = (
        await db.execute(
            select(Tool).where(Tool.org_id == secret.org_id, Tool.name == tool_name)
        )
    ).scalars().first()
    bindings = _provider_bindings(provider, secret)
    # A free registry probe can self-validate on `health --run`. Paid key-verification probes are
    # connect-only: persisting one here would make every manual or future scheduled health run
    # spend the connected team's provider wallet without a per-run approval.
    health_check = (
        {"method": "GET", "path": provider.probe_path, "expect_status": 200}
        if provider.probe_path and provider.probe_cost_micro == 0 else None
    )
    examples = _provider_tool_examples(provider)
    if existing is not None:
        existing.bindings = bindings
        existing.base_url = provider.base_url
        existing.host = _host_of(provider.base_url)
        # Reconnecting is how an already-provisioned tool picks up a probe — or examples — added
        # to the registry since it was made.
        if provider.probe_cost_micro:
            existing.health_check = None
        else:
            existing.health_check = health_check or existing.health_check
        if examples and not existing.examples:
            existing.examples = examples
    else:
        db.add(Tool(
            org_id=secret.org_id, name=tool_name, owner=pending.owner,
            base_url=provider.base_url, host=_host_of(provider.base_url),
            bindings=bindings, health_check=health_check,
            examples=examples,
        ))
    await _upsert_provider_extra_tools(provider, secret, tool_name, pending.owner, db, bindings)


async def _upsert_provider_extra_tools(
    provider, secret: Secret, tool_name: str, owner: str, db: AsyncSession,
    bindings: list[dict] | None = None,
) -> int:
    """Upsert a split-host provider's companion tools; return the number newly created.

    Connect and startup backfill deliberately share this exact write path. A new provider registry
    `extra_tools` entry therefore heals old connections on their next boot without a one-off migration.
    """
    bindings = bindings or _provider_bindings(provider, secret)
    created = 0
    for extra in getattr(provider, "extra_tools", ()) or ():
        extra_name = f"{tool_name}-{extra['suffix']}"
        extra_probe = (
            {"method": "GET", "path": extra["probe_path"], "expect_status": 200}
            if extra.get("probe_path") else None
        )
        prior = (await db.execute(
            select(Tool).where(Tool.org_id == secret.org_id, Tool.name == extra_name)
        )).scalars().first()
        if prior is not None:
            prior.bindings = bindings
            prior.base_url = extra["base_url"]
            prior.host = _host_of(extra["base_url"])
            prior.health_check = extra_probe or prior.health_check
            if extra.get("examples") and not prior.examples:
                prior.examples = extra["examples"]
        else:
            db.add(Tool(
                org_id=secret.org_id, name=extra_name, owner=owner,
                base_url=extra["base_url"], host=_host_of(extra["base_url"]),
                bindings=bindings, health_check=extra_probe,
                examples=extra.get("examples") or [],
            ))
            created += 1
    return created


async def _backfill_provider_extra_tools() -> int:
    """Heal provider connections created before their registry entry gained companion tools.

    A connection qualifies only when its provider-attributed Secret still has the expected main
    Tool and that Tool is bound to the same Secret. This avoids creating orphan companions for a
    partially-deleted connection while keeping the scan generic across all future `extra_tools`.
    """
    async with session_maker() as db:
        provider_secrets = (await db.execute(
            select_team_secrets().where(Secret.provider != "")
        )).scalars().all()
        candidates = [
            (secret, provider)
            for secret in provider_secrets
            if (provider := oauth_providers.get(secret.provider)) is not None
            and (getattr(provider, "extra_tools", ()) or ())
        ]
        if not candidates:
            return 0

        org_ids = {secret.org_id for secret, _ in candidates}
        tools = (await db.execute(select(Tool).where(Tool.org_id.in_(org_ids)))).scalars().all()
        by_org_name = {(tool.org_id, tool.name): tool for tool in tools}
        created = 0
        for secret, provider in candidates:
            tool_name = secret.name or provider.service
            main = by_org_name.get((secret.org_id, tool_name))
            if main is None or not any(
                binding.get("secret_id") == secret.id for binding in (main.bindings or [])
            ):
                continue
            created += await _upsert_provider_extra_tools(
                provider, secret, tool_name, main.owner or secret.owner, db)
        await db.commit()
        if created:
            logging.getLogger("treg").info("backfilled %d provider companion tool(s)", created)
        return created


CATALOG_STAMP_CAP = 12  # a tool's examples are read by a human/agent scanning, not a full API doc


def _provider_tool_examples(provider) -> list[dict]:
    """The provisioned tool's `examples`: the registry's hand-written ones first, then the endpoint
    catalog's verified core operations for the same provider.

    This is what makes a fresh connection immediately useful — the agent gets real paths with the
    inputs they need instead of guessing them from the provider's docs and burning paid calls."""
    out = [dict(e) for e in provider.examples]
    seen = {(e.get("method", "").upper(), (e.get("path") or "").lstrip("/")) for e in out}
    for ex in catalog_store.tool_examples(provider.service):
        if len(out) >= CATALOG_STAMP_CAP:
            break
        key = (ex["method"], ex["path"].lstrip("/"))
        if key in seen:
            continue
        seen.add(key)
        out.append(ex)
    return out


async def _record_connected_identity(provider, blob: dict, client) -> tuple[str, str] | None:
    """Ask the provider who just connected and return its stable id and label.

    Providers with nothing to choose between (LinkedIn acts as the one member who consented) would
    otherwise show a connection with no indication of WHICH account it is. This also captures the
    id the API actually needs — LinkedIn's person URN — so the agent doesn't re-fetch it on every
    call. Best-effort: a failed lookup must never fail the connect."""
    try:
        resp = await client.get(
            f"{provider.base_url.rstrip('/')}{provider.identity_path}",
            headers={"Authorization": f"Bearer {blob.get('access_token')}"},
        )
        if resp.status_code != 200:
            return None
        data = resp.json()
        ident = _dig(data, provider.identity_id_path)
        if type(ident) not in (str, int) or not str(ident).strip():
            return None
        resource_ref = provider.identity_ref_format.format(id=ident)
        label = _dig(data, provider.identity_label_path) if provider.identity_label_path else None
        return resource_ref, str(label) if label else str(ident)
    except Exception as exc:  # noqa: BLE001
        print(f"[oauth] identity lookup failed for {provider.service}: {exc}")
        return None


def _dig(obj, dotted: str):
    """Walk a dotted path through dicts and list indices; None if any hop is missing."""
    for part in dotted.split("."):
        if isinstance(obj, list):
            try:
                obj = obj[int(part)]
            except (ValueError, IndexError):
                return None
        elif isinstance(obj, dict):
            obj = obj.get(part)
        else:
            return None
        if obj is None:
            return None
    return obj


def _refuse_paused(service: str | None) -> None:
    """A paused provider (TREG_PAUSED_PROVIDERS) takes no new connect and no upstream work on an
    existing connection; the connection itself is left exactly as it is."""
    if oauth_providers.is_paused(service):
        raise ConnectError("provider_paused", oauth_providers.paused_detail(service))


class ConnectError(Exception):
    """A framework-neutral connection refusal translated by the HTTP router."""

    def __init__(self, kind: str, detail: str | dict):
        self.kind = kind
        self.detail = detail
        super().__init__(kind)


@dataclass(frozen=True)
class OAuthCallbackOutcome:
    kind: str
    # Set when the consent came from an end user's connect link with a return URL: the browser goes
    # there instead of seeing treg's page.
    return_redirect: str = ""
    # The consent came from an end user's connect link: that person has no terminal to return to.
    for_end_user: bool = False
    # The end user must still choose the account the connection acts on (a Facebook Page): the
    # browser goes to the picker with this single-use token before anything else.
    pick_token: str = ""
    # The team whose connect link it was, for the page an end user sees.
    org_id: int | None = None


# An end user picks their Page in the same browser visit, right after consent; the choice is
# reachable only with this token, which the callback hands to that browser alone.
END_USER_PICK_NS = "end_user_pick"
END_USER_PICK_TTL_S = 15 * 60


def needs_end_user_pick(profile, secret: Secret) -> bool:
    """Whether calls on this end-user connection cannot work until an account is chosen: the
    provider derives a per-resource token (Facebook Pages) or requires discovery (Instagram via a
    Page). A Google site or an ad account is optional: those calls name it themselves."""
    return bool(profile and (profile.discovery_required or profile.resource_token_path)
                and not secret.resource_ref)


def _outcome(kind: str, pending: PendingOAuth | None) -> OAuthCallbackOutcome:
    if pending is None:
        return OAuthCallbackOutcome(kind)
    if not pending.return_url:
        return OAuthCallbackOutcome(
            kind, for_end_user=pending.end_user_id is not None, org_id=pending.org_id)
    ok = kind in {"connected", "done"}
    return OAuthCallbackOutcome(kind, end_user_rules.return_redirect(
        pending.return_url, treg_connect="connected" if ok else "failed",
        provider=pending.provider, reason="" if ok else kind,
    ), for_end_user=True)


async def _replayed(pending: PendingOAuth, db: AsyncSession) -> OAuthCallbackOutcome:
    """The result of a callback opened again. An account choice still open is not a connection, and
    the picker is never reopened from here: the state is in the link, which others may hold."""
    if pending.status != "done":
        return _outcome("already_failed", pending)
    provider = oauth_providers.get(pending.provider) if pending.end_user_id is not None else None
    row = await db.get(Secret, pending.secret_id) if provider and pending.secret_id else None
    if row is not None and needs_end_user_pick(
            provider.profile_for_authorization(pending.authorization_method), row):
        return _outcome("choice_unfinished", pending)
    return _outcome("done", pending)


async def team_name(org_id: int) -> str:
    """What an end user's page calls the team. A team never named is called by its owner's email,
    which an end user must not see."""
    async with session_maker() as db:
        name = (await db.execute(select(Org.name).where(Org.id == org_id))).scalar_one()
    return name if name and "@" not in name else "This app"


END_USER_LINK_RATE_NS = "end_user_links"


async def _limit_end_user_links(org_id: int) -> None:
    """One team's connect links per minute: each one is a pending row and a consent page."""
    async with session_maker() as db:
        await ratestore.sweep(db, END_USER_LINK_RATE_NS)
        ok = await ratestore.rate_check(
            db, END_USER_LINK_RATE_NS,
            [(f"org:{org_id}", get_settings().end_user_links_per_team_minute)], 60, atomic=True)
        await db.commit()
    if not ok:
        raise ConnectError("end_user_rate_limited",
                           "too many connect links for this team; wait a minute and try again")


async def _end_user(org_id: int, external_id: str, owner: str, label: str | None,
                    db: AsyncSession) -> EndUser:
    """The team's end user with this id, created on first use; a label sent now replaces the old."""
    query = select(EndUser).where(EndUser.org_id == org_id, EndUser.external_id == external_id)
    found = (await db.execute(query)).scalars().first()
    if found is None:
        held = (await db.execute(select(func.count()).select_from(EndUser).where(
            EndUser.org_id == org_id))).scalar_one()
        limit = get_settings().end_users_max_per_team
        if held >= limit:
            raise ConnectError("end_user_limit", (
                f"this team already has {limit} end users; remove some before adding more"))
        try:
            async with db.begin_nested():
                found = EndUser(org_id=org_id, external_id=external_id, created_by=owner, label=label)
                db.add(found)
            return found
        except IntegrityError:
            found = (await db.execute(query)).scalars().one()
    if label is not None:
        found.label = label
    return found


def _end_user_capability(provider: oauth_providers.OAuthProvider) -> str:
    """The least an end user is asked for: `read`, where the provider's default sign-in method has it."""
    default = provider.connect_default_capability
    if "read" not in provider.scopes:
        return default
    same_method = provider.authorization_for_capability("read") == provider.authorization_for_capability(default)
    return "read" if same_method else default


async def start_oauth_connection(
    *, org_id: int, owner: str, name: str, provider_name: str | None,
    capability: str | None, connection_id: int | None, client_id: str,
    client_secret: str, auth_uri: str, token_uri: str, scopes: list[str],
    redirect_uri: str | None, end_user_external_id: str = "", return_url: str = "",
    end_user_label: str | None = None, host: str = "", check_existing: bool = False,
) -> dict:
    if end_user_external_id:
        async with session_maker() as db:
            if not (await db.execute(select(Org.end_users_enabled).where(Org.id == org_id))).scalar_one():
                raise ConnectError("end_users_disabled", end_user_rules.DISABLED)
        try:
            end_user_rules.valid_external_id(end_user_external_id)
            end_user_label = end_user_rules.valid_label(end_user_label)
        except end_user_rules.EndUserRuleError as exc:
            raise ConnectError("invalid_end_user", str(exc)) from None
        await _limit_end_user_links(org_id)
        if not provider_name:
            raise ConnectError("invalid_provider", "an end user connects through treg's app: supply `provider`")
        if connection_id is not None:
            raise ConnectError("invalid_provider", "an end user's connection is replaced by connecting again")
        name = ""
    elif return_url:
        raise ConnectError("invalid_return_url", "return_url is only for an end user's connect link")
    if name:
        name = _valid_tool_name(name)
    async with session_maker() as db:
        code_verifier, auth_params, auth_method = "", "", "client_secret_post"
        cid_param, scope_sep = "client_id", " "
        long_lived, long_lived_style, authorization_method = False, "", ""
        connect_guidance = ""

        if provider_name:
            provider = oauth_providers.get(provider_name)
            if provider is None:
                known = ", ".join(sorted(oauth_providers.REGISTRY))
                raise ConnectError(
                    "unknown_provider",
                    f"unknown provider {provider_name!r} (known: {known})",
                )
            _refuse_paused(provider_name)
            # A pasted-key provider has no consent screen and no scopes, so the capability lookup
            # below would fail with "has no capability ''". Name the path that does connect it.
            if provider.uses_pasted_secret:
                raise ConnectError(
                    "pasted_secret_provider",
                    f"{provider.display_name} is connected with a pasted "
                    f"{provider.token_label or 'API key'}, not browser consent. Paste it on the "
                    "dashboard's Connections page, with "
                    f"`treg connections connect --provider {provider.service}` on an up-to-date "
                    "CLI (`treg update`), or via POST /connections/token",
                )
            if provider.auth_kind == "public":
                raise ConnectError(
                    "invalid_provider",
                    _public_nothing_to_connect(provider),
                )
            chosen_capability = capability or (
                _end_user_capability(provider) if end_user_external_id else provider.connect_default_capability)
            try:
                scopes = provider.scopes_for(chosen_capability)
                authorization = provider.authorization_for_capability(chosen_capability)
                profile = provider.profile_for_authorization(authorization.name if authorization else "")
                client_id, client_secret = oauth_providers.credentials(profile, host)
            except ValueError as exc:
                raise ConnectError("invalid_provider", str(exc)) from None
            authorization_method = authorization.name if authorization else ""
            pending_reviews = get_settings().oauth_review_pending_set
            connect_guidance = (
                connection_authorization.description(authorization, pending_reviews)
                if authorization else ""
            )
            capability_guidance = (
                connection_authorization.capability_help(
                    authorization, chosen_capability, pending_reviews,
                )
                if authorization else ""
            )
            if capability_guidance:
                connect_guidance = f"{connect_guidance} {capability_guidance}".strip()
            auth_uri, token_uri = profile.auth_uri, profile.token_uri
            name = name or (authorization.connection_name if authorization else provider.service)
            auth_method = profile.token_endpoint_auth_method
            cid_param, scope_sep = profile.client_id_param, profile.scope_separator
            long_lived = profile.long_lived_exchange
            long_lived_style = profile.long_lived_exchange_style
            if profile.auth_params is not None:
                auth_params = json.dumps(profile.auth_params)
            if profile.pkce:
                code_verifier = crypto.new_token()
            elif profile.pkce_loopback_hex and is_loopback(get_settings().public_url):
                code_verifier = crypto.new_token()
                auth_params = json.dumps({**(profile.auth_params or {}),
                                          "code_challenge": pkce_challenge_hex(code_verifier),
                                          "code_challenge_method": "S256"})
        elif not (client_id and client_secret):
            raise ConnectError(
                "invalid_provider",
                "supply `provider` for a registry connect, or client_id + client_secret to bring your own app",
            )
        if not name:
            raise ConnectError("invalid_provider", "name is required")
        # Sealed before this session's first query, so no connection waits on KMS.
        sealed_client_secret = await credential_cipher.seal(client_secret, org_id=org_id)

        # Reconnecting targets ONE connection. Scoped to the caller's org so a guessed id can't aim a
        # consent at another org's credential, and matched to the provider so a Slack consent can't be
        # made to overwrite a Google one.
        if check_existing and provider_name and connection_id is None and not end_user_external_id:
            candidates = await db.execute(select_team_secrets(
                Secret.id, Secret.name, Secret.resource_name, Secret.resource_ref,
                Secret.granted_scopes, Secret.authorization_method,
            ).where(
                Secret.org_id == org_id, Secret.provider == provider_name, Secret.kind == "oauth",
            ).order_by(Secret.id))
            choices = [
                {"id": row.id, "name": row.name, "resource_name": row.resource_name,
                 "keeps_access": set(row.granted_scopes.split()).issubset(scopes)}
                for row in candidates
                if provider.authorization_method_name(row.authorization_method) == authorization_method
                and (not profile.match_account or not row.resource_ref)
            ]
            if choices:
                return {"existing_connections": choices, "capability": chosen_capability}

        replaces_id = None
        if connection_id is not None:
            target = (await db.execute(select_team_secrets().where(
                Secret.id == connection_id, Secret.org_id == org_id,
            ))).scalars().first()
            if target is None:
                raise ConnectError("unknown_connection", "unknown connection")
            _refuse_paused(target.provider)
            if target.provider != (provider_name or ""):
                raise ConnectError(
                    "invalid_provider",
                    f"connection {connection_id} is {target.provider or 'not a provider connection'}, not {provider_name}",
                )
            target_provider = oauth_providers.get(target.provider) if target.provider else None
            target_method = (
                target_provider.authorization_method_name(target.authorization_method)
                if target_provider else target.authorization_method
            )
            if provider_name and target_method != authorization_method:
                raise ConnectError(
                    "invalid_provider",
                    f"connection {connection_id} uses {target_method or 'the default'} authorization, "
                    f"not {authorization_method or 'the default'} authorization",
                )
            replaces_id = target.id
            name = target.name

        end_user_id = None
        if end_user_external_id:
            org = await db.get(Org, org_id)
            if off := end_user_rules.provider_off(
                    provider_name or "", org.end_user_providers if org else None,
                    get_settings().end_user_paused_set, org.end_user_providers_off if org else None):
                raise ConnectError("end_user_provider_off", off)
            try:
                return_url = end_user_rules.valid_return_url(
                    return_url, org.connect_return_hosts if org else None)
            except end_user_rules.EndUserRuleError as exc:
                raise ConnectError("invalid_return_url", str(exc)) from None
            end_user = await _end_user(org_id, end_user_external_id, owner, end_user_label, db)
            end_user_id = end_user.id  # the callback finds the connection this one replaces

        state = crypto.new_token()
        treg_callback = f"{get_settings().public_url.rstrip('/')}/oauth/callback"
        # The code must come back to treg's OWN callback — a body-supplied redirect_uri pointing elsewhere
        # turns this into a consent-phishing URL builder (a legit provider link that routes the code away).
        if redirect_uri and redirect_uri.rstrip("/") != treg_callback:
            raise ConnectError("invalid_provider", "redirect_uri must be treg's own /oauth/callback")
        redirect_uri = redirect_uri or treg_callback
        pending = PendingOAuth(
            org_id=org_id, state=state, name=name, owner=owner,
            client_id=client_id, client_secret=sealed_client_secret,
            auth_uri=auth_uri, token_uri=token_uri, scopes=scope_sep.join(scopes),
            redirect_uri=redirect_uri, provider=provider_name or "",
            authorization_method=authorization_method if provider_name else "",
            code_verifier=code_verifier, auth_params=auth_params,
            token_endpoint_auth_method=auth_method, client_id_param=cid_param,
            scope_separator=scope_sep, long_lived_exchange=long_lived,
            long_lived_exchange_style=long_lived_style if provider_name else "",
            replaces_secret_id=replaces_id,
            end_user_id=end_user_id, return_url=return_url,
        )
        db.add(pending)
        await db.commit()
        out = {
            "state": state,
            "consent_url": consent_url(pending),
            "redirect_uri": redirect_uri,
            "connect_guidance": connect_guidance,
        }
        if end_user_external_id:
            out["end_user"] = end_user_external_id
            out["provider"] = provider_name
            out["expires_in_seconds"] = health.OAUTH_PENDING_TTL_MIN * 60
        return out


async def _end_user_off(pending: PendingOAuth, db: AsyncSession) -> str:
    """Why this link may not connect its end user now, or "". A team's own link always may."""
    if pending.end_user_id is None:
        return ""
    enabled, allowed, team_off = (await db.execute(
        select(Org.end_users_enabled, Org.end_user_providers, Org.end_user_providers_off)
        .where(Org.id == pending.org_id))).one()
    if not enabled:
        return end_user_rules.DISABLED
    return end_user_rules.provider_off(
        pending.provider or "", allowed, get_settings().end_user_paused_set, team_off)


async def _match_team_account(
    db: AsyncSession, pending: PendingOAuth, identity: tuple[str, str] | None,
) -> Secret | None:
    await db.execute(select(Org.id).where(Org.id == pending.org_id).with_for_update())
    query = select_team_secrets().where(
        Secret.org_id == pending.org_id, Secret.provider == pending.provider,
        Secret.authorization_method == pending.authorization_method, Secret.kind == "oauth",
    )
    if pending.replaces_secret_id is not None:
        target = (await db.execute(query.where(
            Secret.id == pending.replaces_secret_id,
        ).with_for_update())).scalar_one_or_none()
        if target is None:
            raise ConnectError("account_conflict", "This connection was removed. Start again.")
        if not identity or (target.resource_ref and target.resource_ref != identity[0]):
            raise ConnectError("account_conflict", "Could not verify the same account. Sign in with the original account.")
        if not target.resource_ref and (await db.execute(query.where(
            Secret.resource_ref == identity[0],
        ).limit(1))).first():
            raise ConnectError("account_conflict", "This account already has a connection. Reconnect that tool instead.")
    else:
        if not identity:
            if (await db.execute(query.limit(1))).first():
                raise ConnectError("account_conflict", "Could not verify the account. Try connecting again.")
            return None
        matches = (await db.execute(query.where(
            Secret.resource_ref == identity[0],
        ).limit(2).with_for_update())).scalars().all()
        if len(matches) > 1:
            raise ConnectError("account_conflict", "Several connections use this account. Choose Reconnect on the one to keep.")
        target = matches[0] if matches else None
    return target


async def complete_oauth_connection(
    *, state: str, code: str, error: str, client_factory,
) -> OAuthCallbackOutcome:
    # Phase 1 reads and validates the pending grant. Provider requests happen only after this
    # session closes; a slow OAuth or identity endpoint must not hold a pool slot or transaction.
    async with session_maker() as db:
        pending = (
            await db.execute(select(PendingOAuth).where(PendingOAuth.state == state))
        ).scalar_one_or_none()
        if pending is None:
            return OAuthCallbackOutcome("invalid")
        if pending.status != "pending":
            # A browser re-load re-hits this URL with a now-spent code; re-exchanging would fail and
            # flip a successful connect's status to "error". Return the terminal result without redoing it.
            return await _replayed(pending, db)
        if _as_naive(pending.created_at) < _utcnow_naive() - timedelta(minutes=health.OAUTH_PENDING_TTL_MIN):
            pending.status, pending.detail = "error", "expired"  # an old state must not stay redeemable
            await db.commit()
            return _outcome("expired", pending)
        if error or not code:
            pending.status, pending.detail = "error", (error or "no authorization code")[:200]
            await db.commit()
            return _outcome("authorization_failed", pending)
        if pending.end_user_id is not None and (await db.execute(
                select(Membership.id).join(User, User.id == Membership.user_id).where(
                    Membership.org_id == pending.org_id, User.email == pending.owner))).first() is None:
            pending.status, pending.detail = "error", "the member who made this link left the team"
            await db.commit()
            return _outcome("authorization_failed", pending)
        if off := await _end_user_off(pending, db):
            pending.status, pending.detail = "error", off[:200]
            await db.commit()
            return _outcome("turned_off", pending)

    try:
        client = client_factory()
        try:
            blob = await HTTPXOAuthExchangePort(client).exchange_code(pending, code)
        except AddressLookupTimedOut:
            # Refused before the code was sent: it is still unspent, so the grant stays pending and
            # reloading the callback within its lifetime tries again.
            return OAuthCallbackOutcome("exchange_retry")
        provider = oauth_providers.get(pending.provider) if pending.provider else None
        profile = (
            provider.profile_for_authorization(pending.authorization_method)
            if provider else None
        )
        identity = (
            await _record_connected_identity(profile, blob, client)
            if profile and profile.has_identity else None
        )
    except Exception as exc:  # noqa: BLE001
        print(f"[oauth] token exchange failed for state {state}: {exc}")
        async with session_maker() as db:
            current = (
                await db.execute(select(PendingOAuth).where(PendingOAuth.state == state))
            ).scalar_one_or_none()
            if current is not None and current.status == "pending":
                current.status, current.detail = "error", "token exchange failed"
                await db.commit()
        return _outcome("exchange_failed", pending)

    reselect: tuple[int, str, str] | None = None
    reported_scope = blob.pop("reported_scope", None)
    sealed_blob = await credential_cipher.seal(json.dumps(blob), org_id=pending.org_id)
    # Phase 2 stores the result and provisions local rows. Re-read the pending row so two callback
    # deliveries cannot create two credentials after both complete their provider requests.
    current = select(PendingOAuth).where(PendingOAuth.state == state)
    match_account = profile and profile.match_account and pending.end_user_id is None
    protect_existing = match_account or (
        profile and pending.replaces_secret_id is not None and pending.end_user_id is None
    )
    if pending.end_user_id is not None or protect_existing:
        current = current.with_for_update()  # a disconnect cancels this link or removes what it saves
    async with session_maker() as db:
        if protect_existing and db.get_bind().dialect.name == "sqlite":
            # SQLite ignores FOR UPDATE. Acquire its writer lock before reading account identities.
            await db.execute(update(PendingOAuth).where(
                PendingOAuth.state == state, PendingOAuth.status == "pending",
            ).values(status="pending"))
        pending = (await db.execute(current)).scalar_one_or_none()
        if pending is None:
            return OAuthCallbackOutcome("invalid")
        if pending.status != "pending":
            return await _replayed(pending, db)
        if off := await _end_user_off(pending, db):
            pending.status, pending.detail = "error", off[:200]
            await db.commit()
            return _outcome("turned_off", pending)
        try:
            requested = pending.scopes.split(pending.scope_separator or " ")
            retained = set(requested)
            if protect_existing and reported_scope is not None:
                granted = set(reported_scope.replace(",", " ").split())
                granted.update(profile.consent_only_scopes)
                missing = retained.difference(granted, profile.unreported_scopes)
                if missing:
                    logging.getLogger("treg").warning(
                        "OAuth response omitted requested permissions: provider=%s count=%d",
                        profile.service, len(missing),
                    )
                    retained.difference_update(missing)
                requested = [scope for scope in requested if scope in granted]
            scopes = " ".join(filter(None, requested))
            secret = None
            if pending.end_user_id is not None:
                # One connection per end user per provider grant, found now rather than when the
                # link was made: two links consented in turn leave one connection, the newest grant.
                slot = (await db.execute(select(Secret).where(
                    Secret.org_id == pending.org_id, Secret.end_user_id == pending.end_user_id,
                    Secret.provider == (pending.provider or ""),
                    Secret.authorization_method == (pending.authorization_method or ""),
                ).order_by(Secret.id.desc()))).scalars().all()
                secret = slot[0] if slot else None
                for extra in slot[1:]:
                    await db.delete(extra)
            elif match_account:
                secret = await _match_team_account(db, pending, identity)
            elif pending.replaces_secret_id is not None:
                secret = (await db.execute(select_team_secrets().where(
                    Secret.id == pending.replaces_secret_id, Secret.org_id == pending.org_id,
                ).with_for_update())).scalars().first()
                if secret is None:
                    raise ConnectError("account_conflict", "This connection was removed. Start again.")
            if protect_existing and secret is not None:
                if not retained.issuperset(secret.granted_scopes.split()):
                    raise ConnectError(
                        "account_conflict",
                        "This would remove existing permissions. Reconnect with at least the current access.",
                    )
                if (connection_refresh.secret_is_refreshable(secret)
                        and not connection_refresh.is_refreshable(blob)):
                    raise ConnectError(
                        "account_conflict",
                        "The provider did not grant automatic renewal. The existing connection is unchanged.",
                    )
            if secret is None:
                secret = Secret(
                    org_id=pending.org_id,
                    # An end user's connection is found by (end user, provider), never by name.
                    name=pending.name if pending.end_user_id is not None
                    else await _free_connection_name(pending.name, pending.org_id, db),
                    owner=pending.owner, end_user_id=pending.end_user_id,
                    kind="oauth", value=sealed_blob, refreshable=connection_refresh.is_refreshable(blob),
                )
                db.add(secret)
            else:
                secret.value = sealed_blob
                secret.refreshable = connection_refresh.is_refreshable(blob)
                secret.last_error = ""
                secret.last_refresh_at = None
                secret.health_status = "unknown"
                secret.health_detail = ""
                secret.health_checked_at = None
                # The new blob has no derived resource token. Unselect the resource so the tool
                # binds the root token again, then derive the token anew once this commits.
                if profile and profile.resource_token_path and secret.resource_ref:
                    reselect = (secret.id, secret.resource_ref, secret.resource_name)
                    secret.resource_ref, secret.resource_name = "", ""
            secret.provider = pending.provider or ""
            secret.authorization_method = pending.authorization_method or ""
            # granted_scopes stays canonically SPACE-joined whatever dialect went over the wire, so the
            # readers (satisfied_capabilities, the health payload) can keep using a plain .split().
            # TikTok comma-joins its consent scopes; without this normalisation a whole grant would
            # come back as one bogus scope string and every capability would read as unsatisfied.
            secret.granted_scopes = scopes
            if match_account:
                pending.name = secret.name
            secret.expires_at = connection_refresh.expiry_of(blob)
            await db.flush()
            # A connect that yields no callable tool is a dead end — the user consented and got
            # nothing. Auto-provision the provider's tool bound to this credential so the very next
            # thing they can do is make a real proxied call.
            if identity is not None:
                secret.resource_ref, secret.resource_name = identity
            elif profile and profile.has_identity and pending.end_user_id is not None:
                # The new grant may be another account: never show it under the old one's name.
                secret.resource_ref, secret.resource_name = "", ""
            if profile and profile.identity_required and identity is None:
                secret.health_status = "setup_required"
                secret.health_detail = (
                    profile.identity_missing_detail
                    or "The provider did not return a usable account. Confirm the account setup, then connect again."
                )
            elif profile and (profile.can_autoprovision or pending.end_user_id is not None):
                # An end user's connection is reached through the catalog, never a tool of its own.
                if pending.end_user_id is None:
                    await _autoprovision_provider_tool(profile, secret, pending, db)
                if identity is not None:
                    secret.health_status = "ok"
                    secret.health_detail = "The provider returned a usable account."
                    secret.health_checked_at = _utcnow_naive()
            pending.status, pending.secret_id, pending.detail = "done", secret.id, "connected"
            await db.commit()
        except ConnectError as exc:
            pending.status, pending.detail = "error", exc.detail
            await db.commit()
            return _outcome("account_conflict", pending)
        except Exception as exc:  # noqa: BLE001
            await db.rollback()
            pending = (await db.execute(current)).scalar_one_or_none()
            if pending is None:
                return OAuthCallbackOutcome("invalid")
            if pending.status != "pending":
                return await _replayed(pending, db)
            logging.getLogger(__name__).error("OAuth connection storage failed (%s)", type(exc).__name__)
            pending.status, pending.detail = "error", "connection storage failed"
            await db.commit()
            return _outcome("exchange_failed", pending)
    grant = _grant_mark(sealed_blob)
    if reselect is not None:
        await _reselect_after_reconnect(*reselect, org_id=pending.org_id,
                                        client_factory=client_factory, provider=profile,
                                        end_user_grant=grant if pending.end_user_id is not None else "")
    if pending.end_user_id is None:
        return _outcome("connected", pending)
    token = crypto.new_token()
    async with session_maker() as db:
        # Read after any reselection: a reconnect whose grant lost the chosen Page asks again.
        row = await db.get(Secret, secret.id, with_for_update=True)
        if row is None or not needs_end_user_pick(profile, row):
            return _outcome("connected", pending)
        if _grant_mark(row.value) != grant:
            # A newer consent replaced this grant: its own browser chooses, this one never may.
            return _outcome("choice_unfinished", pending)
        # Until the choice is made the connection cannot serve calls: say so where the team
        # looks (Needs attention), in case the end user closes the tab first.
        row.health_status = "setup_required"
        row.health_detail = f"The end user has not chosen a {profile.resource_label} yet."
        row.health_checked_at = _utcnow_naive()
        await ratestore.sweep(db, END_USER_PICK_NS)
        await ratestore.kv_put(db, END_USER_PICK_NS, token, {
            "secret_id": secret.id, "org_id": pending.org_id,
            "provider": pending.provider, "return_url": pending.return_url,
            "grant": grant,
        }, END_USER_PICK_TTL_S)
        await db.commit()
    return OAuthCallbackOutcome("pick", for_end_user=True, pick_token=token)


def _grant_mark(sealed_value: str) -> str:
    return hashlib.sha256(sealed_value.encode()).hexdigest()


async def end_user_pick_choices(*, token: str, client_factory) -> dict:
    """The accounts the end user behind `token` may choose between, listed live. A token belongs
    to the consent that made it: once a newer consent replaced the grant, it has expired."""
    async with session_maker() as db:
        held = await ratestore.kv_get(db, END_USER_PICK_NS, token)
        row = await db.get(Secret, held["secret_id"]) if held else None
        current = _grant_mark(row.value) if row is not None else None
        await db.commit()
    if not held or current != held.get("grant"):
        raise ConnectError("unknown_state", "this choice has expired; start the connect again")
    listing = await list_connection_resources(
        secret_id=held["secret_id"], org_id=held["org_id"], client_factory=client_factory,
        end_user=True, picked_grant=held["grant"])
    return {**listing, "team": await team_name(held["org_id"])}


async def end_user_pick(*, token: str, resource_ref: str, client_factory) -> OAuthCallbackOutcome:
    """Bind the end user's connection to the account they chose, then end the token. Only an
    account the live listing returns may be chosen."""
    listing = await end_user_pick_choices(token=token, client_factory=client_factory)
    match = next((r for r in listing["resources"] if str(r["id"]) == resource_ref), None)
    if match is None:
        raise ConnectError("invalid_resource", f"choose one of the listed {listing['resource_plural']}")
    async with session_maker() as db:
        held = await ratestore.kv_take(db, END_USER_PICK_NS, token)
        await db.commit()
    if not held:
        raise ConnectError("unknown_state", "this choice has expired; start the connect again")
    try:
        await select_connection_resource(
            secret_id=held["secret_id"], resource_ref=resource_ref,
            resource_name=str(match.get("label") or ""), org_id=held["org_id"],
            client_factory=client_factory, end_user=True, picked_grant=held["grant"])
    except Exception:
        # Taking the token kept two submits from both binding; a failed binding gives it back, so
        # a retry needs no new consent.
        async with session_maker() as db:
            await ratestore.kv_put(db, END_USER_PICK_NS, token, held, END_USER_PICK_TTL_S)
            await db.commit()
        raise
    if not held.get("return_url"):
        return OAuthCallbackOutcome("connected", for_end_user=True, org_id=held["org_id"])
    return OAuthCallbackOutcome("connected", end_user_rules.return_redirect(
        held["return_url"], treg_connect="connected", provider=held.get("provider", "")),
        for_end_user=True)


async def _reselect_after_reconnect(
    secret_id: int, resource_ref: str, resource_name: str, *, org_id: int, client_factory,
    provider, end_user_grant: str,
) -> None:
    """Derive the selected resource's call token from a reconnected grant. `end_user_grant`: the
    grant of an end user's own consent; a newer consent's grant is left alone.

    When the new grant no longer reaches the resource, the connection stays on its root token
    and asks for a new selection instead of keeping a binding with nothing behind it."""
    try:
        await select_connection_resource(
            secret_id=secret_id, resource_ref=resource_ref, resource_name=resource_name,
            org_id=org_id, client_factory=client_factory, end_user=bool(end_user_grant),
            picked_grant=end_user_grant,
        )
    except Exception as exc:  # noqa: BLE001 - the reconnect already committed; report, don't 500
        print(f"[oauth] reselecting the resource after reconnect failed: {exc}")
        async with session_maker() as db:
            secret = await _owned_connection(secret_id, org_id, db, end_user=bool(end_user_grant))
            if end_user_grant and _grant_mark(secret.value) != end_user_grant:
                return
            secret.health_status = "setup_required"
            secret.health_detail = (
                f"Reconnected, but the selected {provider.resource_label} is no longer "
                f"reachable. Select a {provider.resource_label} again."
            )
            secret.health_checked_at = _utcnow_naive()
            await db.commit()



def _public_nothing_to_connect(provider) -> str:
    """A public provider has nothing to connect; say whether this server serves its tools."""
    if get_settings().platform_provider_enabled(provider.service):
        return f"{provider.display_name} is a public API with nothing to connect: call its catalog tools directly"
    return (f"{provider.display_name} is a public API with nothing to connect, and this server has not "
            "enabled it, so its tools are not callable here unless your team registers its own tool for its host")

async def connect_with_pasted_secret(
    *, provider_name: str, raw_token: str, org_id: int, owner: str, client_factory,
) -> dict:
    provider = oauth_providers.get(provider_name)
    if provider is not None and provider.auth_kind == "public":
        _refuse_paused(provider_name)  # a paused provider says so first, as every other path does
        raise ConnectError(
            "invalid_token_provider",
            _public_nothing_to_connect(provider),
        )
    if provider is None or not provider.uses_pasted_secret:
        raise ConnectError("invalid_token_provider", "this provider is connected by consent, not a token")
    _refuse_paused(provider_name)
    token = raw_token.strip()
    if not token:
        raise ConnectError("invalid_token", f"{provider.token_label or 'Token'} is required")
    # HTTP Basic providers (DataForSEO, Moz) take a pasted `login:password`; store the Base64 blob so
    # `Basic {secret}` renders the same at connect and on every proxy call. Both dashboards ALSO hand
    # out a ready-made Base64 credential, and encoding that again would make a double-encoded blob the
    # provider rejects. So: if the paste already IS Base64 of a printable `login:password`, keep it. A
    # raw pair can never be mistaken for one (":" is not in the Base64 alphabet, so strict decoding
    # refuses it), and a Base64 blob can never be a working raw pair (it has no ":"), so the branch is
    # unambiguous either way. The injector applies the same rule at call time (`treg secret add`
    # stores the raw pair), so both add paths share one detector.
    if provider.token_encode == "base64":
        token = ensure_base64(token)

    # The credential rides in a header (default) or a query param (Semrush: ?key=…). The cheapest
    # check may also live on a different host than base_url, so honor an absolute probe_url override,
    # and a POST probe with a JSON body (Serpstat's JSON-RPC limits call).
    rendered = provider.token_format.format(secret=token)
    probe_json = dict(provider.probe_json or {})
    sends_probe_json = provider.probe_json is not None or provider.token_location == "json"
    if provider.token_location == "query":
        headers, params = {}, {provider.token_param: rendered}
    elif provider.token_location == "json":
        headers, params = {}, {}
        probe_json[provider.token_param] = rendered
    else:
        headers, params = {provider.token_header: rendered}, {}
    headers.update(dict(provider.required_headers))
    probe_url = provider.probe_url or f"{provider.base_url.rstrip('/')}{provider.probe_path}"
    # httpx REPLACES a URL's own query string when `params=` is passed, so a probe_path like
    # `/autocomplete?field=title&text=data` (PDL, Akta, JustOneAPI, SpyFu) would lose its required
    # params. Merge the path's query into params ourselves (params, i.e. the credential for a query
    # provider, wins on a key collision).
    split = urlsplit(probe_url)
    if split.query:
        params = {**dict(parse_qsl(split.query, keep_blank_values=True)), **params}
        probe_url = urlunsplit((split.scheme, split.netloc, split.path, "", split.fragment))
    try:
        client = client_factory()
        resp = await client.request(
            provider.probe_method or "GET", probe_url,
            headers=headers, params=params, json=probe_json if sends_probe_json else None,
        )
    except Exception as exc:  # noqa: BLE001
        raise ConnectError(
            "provider_unreachable", f"could not reach {provider.display_name}: {exc}"
        ) from None
    # Try to parse the body as JSON regardless of the content-type header: ScrapeCreators returns a
    # real JSON body labelled `text/plain`, and its `token_verify_field` (creditCount) lives there. A
    # genuinely non-JSON key check (Semrush's CSV/number balance) simply throws and leaves payload
    # empty, falling through to the `text_error` branch.
    ctype = resp.headers.get("content-type", "")
    payload: dict = {}
    if resp.status_code < 500:
        try:
            parsed = resp.json()
            payload = parsed if isinstance(parsed, dict) else {}
        except Exception:  # noqa: BLE001
            payload = {}
    # Some providers answer HTTP 200 even for a BAD key and signal validity only in the body: a JSON
    # field (Slack: "ok"; Apollo: "is_logged_in") or an "ERROR ..." text line (Semrush). An HTTP
    # status alone would happily accept a dead key, so check all three signals.
    field_bad = bool(provider.token_verify_field) and not payload.get(provider.token_verify_field)
    field_reject = bool(provider.token_reject_field) and bool(payload.get(provider.token_reject_field))
    equals_bad = bool(provider.token_ok_field) and str(payload.get(provider.token_ok_field)) != provider.token_ok_value
    # Usually any >=400 is a bad key; a provider with no free probe (Coresignal) POSTs an empty body so
    # a VALID key answers 400 — there only 401/403 mean the key itself is bad.
    status_reject = (
        resp.status_code in provider.probe_reject_statuses
        if provider.probe_reject_statuses else resp.status_code >= 400
    )
    text_error = (
        resp.status_code < 400
        and not ctype.startswith("application/json")
        and resp.text.lstrip().upper().startswith("ERROR")
    )
    deferred = resp.status_code in provider.probe_deferred_statuses
    if (status_reject and not deferred) or field_bad or field_reject or equals_bad or text_error:
        error = payload.get("error")
        why = (
            # Google-style envelopes nest the reason: {"error": {"code": 400, "message": ...}}.
            (error.get("message") if isinstance(error, dict) else error)
            or (payload.get("ErrorMessage") if equals_bad else None)
            or (f"{provider.token_verify_field}=false" if field_bad else None)
            or (resp.text.strip()[:80] if text_error else f"HTTP {resp.status_code}")
        )
        raise ConnectError(
            "invalid_token", f"{provider.display_name} rejected that token ({why})"
        )

    sealed = await credential_cipher.seal(token, org_id=org_id)
    async with session_maker() as db:
        secret = (await db.execute(
            select_team_secrets().where(Secret.org_id == org_id, Secret.provider == provider.service)
        )).scalars().first()
        if secret is None:
            secret = Secret(
                org_id=org_id, name=provider.service, owner=owner, kind="env",
                value=sealed, provider=provider.service,
            )
            db.add(secret)
        else:
            secret.value = sealed
        if provider.token_scopes_header:
            granted = resp.headers.get(provider.token_scopes_header, "")
            if granted:
                secret.granted_scopes = " ".join(x.strip() for x in granted.split(",") if x.strip())
        secret.last_error = ""
        if deferred:
            secret.health_status, secret.health_detail = (
                "unknown", f"credential pair not checked yet; add {provider.extra_credential_label}"
            )
            secret.health_checked_at = None
        else:
            secret.health_status, secret.health_detail = "ok", "token verified at connect"
            secret.health_checked_at = _utcnow_naive()
        if provider.has_identity:
            ident = _dig(payload, provider.identity_id_path)
            if ident:
                secret.resource_ref = provider.identity_ref_format.format(id=ident)
                label = _dig(payload, provider.identity_label_path) if provider.identity_label_path else None
                secret.resource_name = str(label) if label else str(ident)
        await db.flush()

        pending = PendingOAuth(
            org_id=org_id, state="", name=provider.service, owner=owner,
            client_id="", client_secret="", auth_uri="", token_uri="", redirect_uri="",
        )
        await _autoprovision_provider_tool(provider, secret, pending, db)
        await db.commit()
        await db.refresh(secret)
        return connection_refresh.connection_view(secret)


async def get_oauth_status(*, state: str, org_id: int) -> dict:
    async with session_maker() as db:
        pending = (
            await db.execute(
                select(PendingOAuth).where(PendingOAuth.state == state, PendingOAuth.org_id == org_id)
            )
        ).scalar_one_or_none()
        if pending is None:
            raise ConnectError("unknown_state", "unknown oauth state")
        return {
            "status": pending.status,
            "secret_id": pending.secret_id,
            "detail": pending.detail,
            "name": pending.name,
        }


async def _owned_connection(
    secret_id: int, org_id: int, db: AsyncSession, *, end_user: bool = False,
) -> Secret:
    """One connection of the team; an end user's only for that end user's own connect (`end_user`)."""
    secret = (
        await db.execute(
            (select(Secret) if end_user else select_team_secrets())
            .where(Secret.id == secret_id, Secret.org_id == org_id)
        )
    ).scalars().first()
    if secret is None or (secret.kind != "oauth" and not secret.provider):
        raise ConnectError("unknown_connection", "unknown connection")
    return secret


async def _enrich_resource_labels(provider, resources: list[dict], token: str, client) -> None:
    """Replace id-only labels with the upstream's human name, in place.

    Runs the lookups concurrently — six sequential round-trips to Google would make the picker feel
    broken. A row whose lookup fails keeps its id: a partial list beats an error, since the user may
    not have access to every account the listing returned."""
    async def one(row: dict) -> None:
        bare = str(row["id"]).rsplit("/", 1)[-1]
        headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
        if provider.needs_extra_credential:
            headers[provider.extra_credential_header] = provider.platform_extra_credential
        if provider.enrich_header_name:
            headers[provider.enrich_header_name] = provider.enrich_header_value.format(id=bare)
        try:
            resp = await client.post(
                f"{provider.discovery_base.rstrip('/')}{provider.enrich_path.format(id=bare)}",
                headers=headers, json=provider.enrich_body or {},
            )
            if resp.status_code == 200:
                label = _dig(resp.json(), provider.enrich_label_path)
                if label:
                    row["label"] = str(label)
        except Exception:  # noqa: BLE001 — a naming lookup must never break the picker
            pass

    await asyncio.gather(*(one(r) for r in resources if r.get("id")))


async def list_connections(*, org_id: int) -> list[dict]:
    async with session_maker() as db:
        rows = (
            await db.execute(
                select_team_secrets().where(
                    Secret.org_id == org_id,
                    # A connection is "something a registry connect produced", NOT "an oauth blob".
                    # Bring-your-own-token providers (Slack) store a plain string with kind "env".
                    or_(Secret.kind == "oauth", Secret.provider != ""),
                )
            )
        ).scalars().all()
        out = []
        for s in rows:
            view = connection_refresh.connection_view(s)
            if oauth_providers.is_paused(s.provider):
                # Kept and untouched while paused: the dashboard shows this instead of a health error.
                # Its provider is out of /oauth/providers then, so the name rides on the row itself.
                view["paused"] = True
                view["paused_message"] = oauth_providers.paused_message(s.provider)
                view["provider_display_name"] = getattr(
                    oauth_providers.get(s.provider), "display_name", s.provider)
            provider = oauth_providers.get(s.provider) if s.provider else None
            if provider is not None:
                method_name = provider.authorization_method_name(s.authorization_method)
                profile = provider.profile_for_authorization(method_name)
                granted = s.granted_scopes.split()
                have = provider.satisfied_capabilities(granted)
                view["capabilities"] = have
                in_review = oauth_providers.review_pending_scopes(provider, granted)
                view["scopes_in_review"] = in_review
                view["review_note"] = (
                    oauth_providers.review_pending_note(provider, in_review) if in_review else ""
                )
                # Providers don't backfill scopes onto an issued grant, so a capability the user never
                # consented to can only be added by re-consenting. Naming the gap here is what turns an
                # opaque upstream 403 into "reconnect to enable write".
                if profile.match_account:
                    view["account_identity"] = True
                if provider.identity_is_handle and s.resource_ref:
                    view["account_handle"] = (
                        s.resource_name.lstrip("@") if s.resource_name != s.resource_ref else ""
                    )
                view["authorization_method"] = method_name or "default"
                method = next(
                    (m for m in provider.authorization_methods if m.name == method_name), None
                )
                view["authorization_method_label"] = method.display_name if method else "Connected"
                view["supports_discovery"] = profile.supports_discovery
                view["resource_label"] = profile.resource_label
                eligible = method.capabilities if method else tuple(provider.capabilities)
                view["missing_capabilities"] = [c for c in eligible if c not in have]
                if not profile.extra_credential_is_platform:
                    view["extra_credential_note"] = profile.extra_credential_note
                view["extra_credential_label"] = profile.extra_credential_label
                # Outstanding only while no tool exists for this provider — once one does, the second
                # credential has been supplied and the connection is callable.
                if profile.needs_extra_credential and not profile.extra_credential_is_platform:
                    built = (await db.execute(
                        select(Tool).where(Tool.org_id == org_id, Tool.name == (s.name or provider.service))
                    )).scalars().first()
                    view["needs_extra_credential"] = built is None
            out.append(view)
        out.sort(key=lambda c: (c["provider"] or "~", c["name"]))
        return out


async def _connection_for_upstream(
    *, secret_id: int, org_id: int, client, end_user: bool = False,
) -> tuple[Secret, str]:
    """Load one connection and delegate freshness to the single domain implementation."""
    async with session_maker() as db:
        secret = await _owned_connection(secret_id, org_id, db, end_user=end_user)
        _refuse_paused(secret.provider)
        await db.commit()  # end the read before the credential opens over the network
        try:
            await connection_refresh.ensure_fresh(
                secret, db, HTTPXOAuthRefreshPort(client), oauth_providers.platform_refresh_blob,
                credentials=credential_cipher.Credentials(),
            )
        except AddressLookupTimedOut:
            raise ConnectError(
                "provider_unreachable",
                "could not renew this connection: its token endpoint address lookup timed out",
            ) from None
    return secret, await credential_cipher.unseal(secret.value, org_id=secret.org_id)


def _with_appsecret_proof(provider, client_id: str, token: str, url: str) -> str:
    """`url` with Meta's `appsecret_proof` appended when treg's app requires one for `token`."""
    proof = oauth_providers.appsecret_proof(provider, client_id, token, url)
    return f"{url}{'&' if '?' in url else '?'}appsecret_proof={proof}" if proof else url


DISCOVER_MAX_PAGES = 50
_GRAPH_NEXT_DROPPED = frozenset({"access_token", "appsecret_proof"})


def _with_query(url: str, **params: str) -> str:
    parts = urlsplit(url)
    query = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if k not in params]
    return urlunsplit(parts._replace(query=urlencode([*query, *params.items()])))


def _json_body(resp) -> dict:
    try:
        body = resp.json()
    except Exception:  # noqa: BLE001
        return {}
    return body if isinstance(body, dict) else {}


def _first_page_url(provider, url: str) -> str:
    if not provider.discover_page_size:
        return url
    size_param = "limit" if provider.discover_paging == "graph" else "pageSize"
    return _with_query(url, **{size_param: str(provider.discover_page_size)})


def _graph_next_url(provider, holder) -> str:
    """Meta's `paging.next` carries the user token in its query, so only a link on the discovery
    host is followed, with that token and any proof removed; the caller signs it again."""
    paging = holder.get("paging") if isinstance(holder, dict) else None
    link = paging.get("next") if isinstance(paging, dict) else None
    if not isinstance(link, str) or not link:
        return ""
    parts, base = urlsplit(link), urlsplit(provider.discovery_base)
    if (parts.scheme, parts.netloc) != (base.scheme, base.netloc):
        return ""
    query = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True)
             if k not in _GRAPH_NEXT_DROPPED]
    return urlunsplit(parts._replace(query=urlencode(query)))


def _next_page_url(provider, url: str, body: dict) -> str:
    if provider.discover_paging == "google":
        token = body.get("nextPageToken")
        return _with_query(url, pageToken=str(token)) if token else ""
    if provider.discover_paging == "graph":
        return _graph_next_url(provider, body)
    return ""


async def _get_every_page(provider, client, url: str, *, sign, headers: dict, key: str):
    """GET a listing and every page after it, up to DISCOVER_MAX_PAGES. Returns the merged rows
    with the last response and body; a failed page ends the walk and is the one returned."""
    rows: list = []
    page_url = _first_page_url(provider, url)
    for _page in range(DISCOVER_MAX_PAGES):
        resp = await client.get(sign(page_url), headers=headers)
        body = _json_body(resp)
        if resp.status_code >= 400 or body.get("ok") is False:
            break
        rows.extend(body.get(key) or [])
        page_url = _next_page_url(provider, page_url, body)
        if not page_url:
            break
    return rows, resp, body


async def _get_optional_pages(provider, client, url: str, *, sign, headers: dict, key: str) -> list:
    """An optional listing: any failed page, first or later, ends the walk and keeps the rows
    the pages before it returned."""
    rows: list = []
    page_url = _first_page_url(provider, url)
    for _page in range(DISCOVER_MAX_PAGES):
        try:
            resp = await client.get(sign(page_url), headers=headers)
        except Exception:  # noqa: BLE001
            break
        body = _json_body(resp)
        if resp.status_code >= 400 or body.get("ok") is False:
            break
        rows.extend(body.get(key) or [])
        page_url = _next_page_url(provider, page_url, body)
        if not page_url:
            break
    return rows


async def _nested_list_rows(provider, client, holder, path: str, *, sign, headers: dict) -> list:
    """Rows at `path` inside one holder (e.g. `owned_pages.data` of a business), following that
    nested edge's own Graph paging. A failed later page keeps the rows already read."""
    rows = [item for item in (_dig(holder, path) or []) if isinstance(item, dict)]
    if provider.discover_paging != "graph" or "." not in path:
        return rows
    edge_path, key = path.rsplit(".", 1)
    page_url = _graph_next_url(provider, _dig(holder, edge_path))
    for _page in range(DISCOVER_MAX_PAGES):
        if not page_url:
            break
        try:
            resp = await client.get(sign(page_url), headers=headers)
        except Exception:  # noqa: BLE001
            break
        body = _json_body(resp)
        if resp.status_code >= 400:
            break
        rows.extend(item for item in (body.get(key) or []) if isinstance(item, dict))
        page_url = _graph_next_url(provider, body)
    return rows


async def list_connection_resources(
    *, secret_id: int, org_id: int, client_factory, end_user: bool = False, picked_grant: str = "",
) -> dict:
    """`picked_grant`: the grant an end user's picker belongs to; no other grant's accounts are listed."""
    client = client_factory()
    secret, raw = await _connection_for_upstream(
        secret_id=secret_id, org_id=org_id, client=client, end_user=end_user,
    )
    if picked_grant and _grant_mark(secret.value) != picked_grant:
        raise ConnectError("unknown_state", "this choice has expired; start the connect again")
    provider = oauth_providers.get(secret.provider)
    if provider is not None:
        provider = provider.profile_for_authorization(
            provider.authorization_method_name(secret.authorization_method)
        )
    if provider is None or not provider.supports_discovery:
        raise ConnectError(
            "no_resource_discovery",
            f"{secret.provider or 'this provider'} has nothing to choose between — it acts on your whole account",
        )
    client_id = ""
    if provider.uses_pasted_secret:
        token = raw
        disc_headers = {provider.token_header: provider.token_format.format(secret=raw)}
    else:
        blob = json.loads(raw)
        token = blob.get("access_token") or blob.get("token")
        disc_headers = {"Authorization": f"Bearer {token}"}
        client_id = str(blob.get("client_id") or "")
    if provider.needs_extra_credential:
        disc_headers[provider.extra_credential_header] = provider.platform_extra_credential

    # All provider I/O is outside a database session, including optional enrichment.
    disc_url = f"{provider.discovery_base.rstrip('/')}{provider.discover_path}"

    def sign(url: str) -> str:
        return _with_appsecret_proof(provider, client_id, token, url)

    rows, resp, body = await _get_every_page(
        provider, client, disc_url, sign=sign, headers=disc_headers, key=provider.discover_key,
    )
    if resp.status_code >= 400 or body.get("ok") is False:
        err = body.get("error")
        if provider.service == "youtube" and isinstance(err, dict) and any(
            item.get("reason") == "quotaExceeded"
            for item in err.get("errors", []) if isinstance(item, dict)
        ):
            raise ConnectError(
                "resource_discovery_failed",
                {"code": "youtube_quota_exceeded"},
            )
        upstream = err.get("message", "") if isinstance(err, dict) else (err or "")
        if not upstream:
            upstream = (resp.text or "")[:200]
        raise ConnectError(
            "resource_discovery_failed",
            f"could not list {provider.resource_plural} ({resp.status_code}): {upstream}".strip(),
        )
    if provider.discover_nested_key:
        rows = [
            nested for row in rows if isinstance(row, dict)
            for nested in (row.get(provider.discover_nested_key) or [])
        ]
    if provider.discover_extra_path:
        extra_url = f"{provider.discovery_base.rstrip('/')}{provider.discover_extra_path}"
        for holder in await _get_optional_pages(
            provider, client, extra_url, sign=sign, headers=disc_headers, key=provider.discover_key,
        ):
            for path in provider.discover_extra_list_paths:
                rows.extend(await _nested_list_rows(
                    provider, client, holder, path, sign=sign, headers=disc_headers,
                ))
    label_field = provider.discover_label_field or provider.discover_id_field
    resources = [
        {"id": row, "label": row.rsplit("/", 1)[-1], "raw": row}
        if isinstance(row, str) else {
            "id": _dig(row, provider.discover_id_field),
            "label": _dig(row, label_field), "raw": row,
        }
        for row in rows if isinstance(row, (dict, str))
    ]
    if provider.discover_extra_path:
        seen: set = set()
        resources = [
            item for item in resources
            if item["id"] and not (item["id"] in seen or seen.add(item["id"]))
        ]
    if provider.supports_enrichment:
        await _enrich_resource_labels(provider, resources, token, client)

    async with session_maker() as db:
        current = await _owned_connection(secret_id, org_id, db, end_user=end_user)
        if current.value != secret.value:
            raise ConnectError(
                "connection_changed",
                "the connection changed during account discovery; list the accounts again",
            )
        setup_required = provider.discovery_required and not resources
        if setup_required:
            current.health_status = "setup_required"
            current.health_detail = (
                provider.empty_resource_detail or "No usable account was returned."
            )
        elif not (current.end_user_id is not None and current.health_status == "setup_required"
                  and needs_end_user_pick(provider, current)):
            # An end user's connection waiting for its choice stays in Needs attention until
            # end_user_pick binds one; showing the choices is not making it.
            current.health_status, current.health_detail = "ok", "listed upstream resources"
        current.health_checked_at = _utcnow_naive()
        if current.resource_ref and not current.resource_name:
            match = next((item for item in resources if item["id"] == current.resource_ref), None)
            if match and match["label"]:
                current.resource_name = match["label"]
        await db.commit()
        selected = current.resource_ref
    return {
        "provider": provider.service,
        "resource_label": provider.resource_label,
        "resource_plural": provider.resource_plural,
        # A derived resource token reaches only the selected resource, so no other works per call.
        "resource_scoped": bool(provider.resource_token_path),
        "selected": selected,
        "resources": resources,
        "setup_required": setup_required,
        "setup_detail": provider.empty_resource_detail if setup_required else "",
    }


async def select_connection_resource(
    *, secret_id: int, resource_ref: str, resource_name: str, org_id: int, client_factory,
    end_user: bool = False, picked_grant: str = "",
) -> dict:
    """`picked_grant`: the grant an end user's picker belongs to. Their choice binds only that grant
    and marks the connection ready in the same commit."""
    provider = None
    source_value = ""
    setup_fields: dict[str, str] | None = None
    client = client_factory()
    secret, _ = await _connection_for_upstream(
        secret_id=secret_id, org_id=org_id, client=client, end_user=end_user,
    )
    provider = oauth_providers.get(secret.provider) if secret.provider else None
    if provider is not None:
        provider = provider.profile_for_authorization(
            provider.authorization_method_name(secret.authorization_method)
        )
    if provider and provider.match_account:
        raise ConnectError("invalid_resource", "The provider sets this account at sign-in.")
    if provider and provider.resource_token_path:
        source_value = secret.value
        granted_scopes = secret.granted_scopes

    # Resource discovery and provider setup are external work. Do them after the read session is
    # closed so provider latency cannot hold a database connection or transaction open.
    if provider and provider.resource_token_path:
        setup_fields = await _resolve_resource_call_token(
            provider, source_value, org_id, granted_scopes, resource_ref, client,
        )
        # The merged blob is sealed before the write session, against the value it was derived
        # from; the session below refuses it if the connection changed in between.
        stored_fields = await _sealed_with_resource_call_token(source_value, org_id, setup_fields)

    async with session_maker() as db:
        secret = await _owned_connection(secret_id, org_id, db, end_user=end_user)
        if picked_grant:
            if _grant_mark(secret.value) != picked_grant:
                raise ConnectError("unknown_state", "this choice has expired; start the connect again")
            if secret.health_status == "setup_required":
                secret.health_status, secret.health_detail = "ok", f"{provider.resource_label} chosen"
                secret.health_checked_at = _utcnow_naive()
        if setup_fields is not None:
            # A reconnect can replace the OAuth blob while the provider call is in flight. Do not
            # combine a derived credential from the old grant with the new root credential.
            if secret.value != source_value:
                raise ConnectError(
                    "connection_changed",
                    "the connection changed during resource setup; select the resource again",
                )
            secret.value = stored_fields
            await _upgrade_resource_call_bindings(provider, secret, db)
        secret.resource_ref = resource_ref
        secret.resource_name = resource_name
        # Picking a property/site/account is the moment we finally KNOW the id every real call needs -
        # so render it straight into the provisioned tool's examples as a ready-made call, instead of
        # leaving agents to hunt for it through the vendor's admin API. Re-picking replaces the stamped
        # example rather than piling them up.
        tmpl = getattr(provider, "resource_example", None) if provider else None
        if tmpl and resource_ref:
            rendered = {
                k: v.replace("{resource}", resource_ref)
                    .replace("{resource_name}", resource_name or resource_ref)
                if isinstance(v, str) else v
                for k, v in tmpl.items()
            }
            # The marker is what makes re-picking REPLACE: a stamp for property A and one for property B
            # share no path, so path-matching would let them pile up, one stale and confidently wrong.
            rendered["stamped"] = "resource"
            tool = (await db.execute(select(Tool).where(
                Tool.org_id == org_id, Tool.name == (secret.name or provider.service)
            ))).scalars().first()
            if tool is not None:
                others = [e for e in (tool.examples or [])
                          if e.get("stamped") != "resource" and e.get("path") != tmpl["path"]]
                tool.examples = [rendered] + others
        await db.commit()
        await db.refresh(secret)
        return connection_refresh.connection_view(secret)


async def _resolve_resource_call_token(
    provider, encrypted_value: str, org_id: int, granted_scopes: str, resource_ref: str, client,
) -> dict[str, str]:
    """Resolve a resource-scoped call token without exposing it to the picker.

    The root OAuth token remains in ``access_token`` for refresh and future resource discovery.
    Provider HTTP work is complete before the caller opens the write transaction.
    """
    blob = json.loads(await credential_cipher.unseal(encrypted_value, org_id=org_id))
    root_token = blob.get("access_token") or blob.get("token")
    headers = {"Authorization": f"Bearer {root_token}"}

    def sign(url: str) -> str:
        return _with_appsecret_proof(provider, str(blob.get("client_id") or ""), root_token, url)

    async def fetch(path: str) -> list[dict]:
        try:
            url = f"{provider.discovery_base.rstrip('/')}{path}"
            rows, resp, body = await _get_every_page(
                provider, client, url, sign=sign, headers=headers, key=provider.discover_key,
            )
        except Exception as exc:
            raise ConnectError(
                "resource_token_failed", "could not resolve the selected account credential"
            ) from exc
        if resp.status_code >= 400:
            err = body.get("error", {}) if isinstance(body, dict) else {}
            detail = err.get("message", "") if isinstance(err, dict) else ""
            raise ConnectError(
                "resource_token_failed",
                f"could not resolve the selected account credential ({resp.status_code}): {detail}".rstrip(": "),
            )
        return rows

    rows = await fetch(provider.resource_token_path)
    if provider.resource_token_extra_path:
        extra_url = f"{provider.discovery_base.rstrip('/')}{provider.resource_token_extra_path}"
        for holder in await _get_optional_pages(
            provider, client, extra_url, sign=sign, headers=headers, key=provider.discover_key,
        ):
            for path in provider.resource_token_extra_list_paths:
                rows.extend(await _nested_list_rows(
                    provider, client, holder, path, sign=sign, headers=headers,
                ))

    match = next((row for row in rows if isinstance(row, dict)
                  and str(_dig(row, provider.resource_token_id_field)) == resource_ref), None)
    call_token = _dig(match, provider.resource_token_value_field) if match else None
    if not call_token:
        raise ConnectError(
            "invalid_resource",
            f"the selected {provider.resource_label} has no accessible call credential",
        )

    fields = {provider.call_token_field: str(call_token)}
    for name, dotted_path in provider.resource_token_context_fields:
        value = _dig(match, dotted_path)
        if value is not None:
            fields[name] = str(value)
    await _run_resource_setup(
        provider, granted_scopes, resource_ref, fields, str(call_token), client,
        client_id=str(blob.get("client_id") or ""),
    )
    return fields


async def _sealed_with_resource_call_token(value: str, org_id: int, fields: dict[str, str]) -> str:
    """The sealed OAuth blob `value` with the resolved provider fields merged in."""
    blob = json.loads(await credential_cipher.unseal(value, org_id=org_id))
    blob.update(fields)
    return await credential_cipher.seal(json.dumps(blob), org_id=org_id)


async def _upgrade_resource_call_bindings(provider, secret: Secret, db: AsyncSession) -> None:
    """Make older provisioned tools inject the provider's selected call credential."""

    # Connections made before resource-scoped tokens existed still have an `access_token` binding
    # on their provisioned tool. Re-selecting the account must upgrade those in place; requiring a
    # second OAuth reconnect would be unnecessary friction, and leaving them unchanged would make
    # the newly stored call token inert. Restrict the rewrite to OAuth bindings for this Secret so
    # unrelated credentials and constant headers remain untouched.
    tools = (await db.execute(select(Tool).where(Tool.org_id == secret.org_id))).scalars().all()
    for tool in tools:
        changed = False
        bindings = []
        for original in tool.bindings or []:
            binding = dict(original)
            if (binding.get("secret_id") == secret.id
                    and binding.get("injector") == "oauth"
                    and "{secret}" in binding.get("format", "")):
                binding["secret_field"] = provider.call_token_field
                changed = True
            bindings.append(binding)
        if changed:
            tool.bindings = bindings


async def _run_resource_setup(
    provider, granted_scopes: str, resource_ref: str, context: dict[str, str],
    call_token: str, client, *, client_id: str = "",
) -> None:
    """Run a provider-declared setup request when the selected grant permits it.

    The operation happens before the selected resource is committed, so a failed upstream
    request cannot leave a connection that looks ready while its required setup is incomplete.
    The resource-scoped credential stays in the Authorization header and never enters an error or
    response body.
    """
    if not provider.resource_setup_method or not provider.resource_setup_path:
        return
    if (provider.resource_setup_scope
            and provider.resource_setup_scope not in granted_scopes.split()):
        return
    values = {"resource_id": resource_ref, **context}
    try:
        path = provider.resource_setup_path.format(**values)
        payload = {
            name: value.format(**values)
            for name, value in provider.resource_setup_payload
        }
        token_value = provider.resource_setup_token_format.format(token=call_token)
    except KeyError as exc:
        raise ConnectError(
            "resource_setup_failed",
            f"could not set up the selected {provider.resource_label}: required context is missing",
        ) from exc
    kwargs: dict = {"headers": {provider.resource_setup_token_header: token_value}}
    if provider.resource_setup_payload_location == "json":
        kwargs["json"] = payload
    elif provider.resource_setup_payload_location == "form":
        kwargs["data"] = payload
    else:
        kwargs["params"] = payload
    url = f"{provider.base_url.rstrip('/')}{path}"
    if proof := oauth_providers.appsecret_proof(provider, client_id, call_token, url):
        if "params" in kwargs:  # httpx's params= would replace a query placed on the URL
            kwargs["params"]["appsecret_proof"] = proof
        else:
            url = f"{url}{'&' if '?' in url else '?'}appsecret_proof={proof}"
    try:
        response = await client.request(provider.resource_setup_method, url, **kwargs)
    except Exception as exc:
        raise ConnectError(
            "resource_setup_failed",
            f"could not set up the selected {provider.resource_label}",
        ) from exc
    try:
        body = response.json()
    except Exception:  # noqa: BLE001 — a provider can declare that any 2xx response is sufficient
        body = {}
    expected = provider.resource_setup_success_value
    success = response.status_code < 400
    if provider.resource_setup_success_field:
        success = success and _dig(body, provider.resource_setup_success_field) == expected
    if not success:
        error = body.get("error", {}) if isinstance(body, dict) else {}
        detail = error.get("message", "") if isinstance(error, dict) else ""
        suffix = f" ({response.status_code}): {detail}" if detail else f" ({response.status_code})"
        raise ConnectError(
            "resource_setup_failed",
            f"could not set up the selected {provider.resource_label}{suffix}",
        )


async def supply_extra_credential(
    *, secret_id: int, value: str, org_id: int, owner: str,
) -> dict:
    async with session_maker() as db:
        secret = await _owned_connection(secret_id, org_id, db)
        _refuse_paused(secret.provider)
        provider = oauth_providers.get(secret.provider)
        if provider is None or not provider.needs_extra_credential:
            raise ConnectError("no_extra_credential", "this provider needs no extra credential")
        value = value.strip()
        if not value:
            raise ConnectError("extra_credential_required", f"{provider.extra_credential_label} is required")
        await db.commit()  # seal with no transaction held: KMS is network I/O
        sealed = await credential_cipher.seal(value, org_id=org_id)

        name = f"{provider.service}-{provider.extra_credential_name}"
        extra = (await db.execute(
            select_team_secrets().where(Secret.org_id == org_id, Secret.name == name)
        )).scalars().first()
        if extra is None:
            extra = Secret(org_id=org_id, name=name, owner=owner, kind="env", value=sealed)
            db.add(extra)
            await db.flush()
        else:  # re-supplying replaces it — the usual reason is a rotated token
            extra.value = sealed

        # The primary binding must match how THIS provider authenticates - OAuth bearer for Google Ads,
        # but a pasted-key provider (Tomba's X-Tomba-Key + X-Tomba-Secret pair) injects a plain header,
        # so build the primary half with the same helper the connect flow uses.
        bindings = _provider_bindings(provider, secret) + [
            {"secret_id": extra.id, "injector": "env",
             "location": provider.extra_credential_location,
             "name": provider.extra_credential_name, "format": "{secret}"},
        ]
        tool = (await db.execute(
            select(Tool).where(Tool.org_id == org_id, Tool.name == (secret.name or provider.service))
        )).scalars().first()
        if tool is None:
            tool = Tool(org_id=org_id, name=secret.name or provider.service, owner=owner,
                        base_url=provider.base_url, host=_host_of(provider.base_url), bindings=bindings)
            db.add(tool)
        else:
            tool.bindings = bindings
        await db.commit()
        await db.refresh(secret)
        return {
            **connection_refresh.connection_view(secret),
            "tool": provider.service,
            "ready": True,
        }


async def revoke_connection(*, secret_id: int, org_id: int) -> dict:
    async with session_maker() as db:
        secret = await _owned_connection(secret_id, org_id, db)
        provider_service = secret.provider
        removed_tools: list[str] = []

        tools = (await db.execute(select(Tool).where(Tool.org_id == org_id))).scalars().all()
        for tool in tools:
            bindings = [b for b in (tool.bindings or []) if b.get("secret_id") != secret_id]
            if len(bindings) == len(tool.bindings or []):
                continue  # this tool never used the credential
            if tool.name == provider_service or not bindings:
                await db.delete(tool)  # treg's own auto-provisioned tool, or nothing left to inject
                removed_tools.append(tool.name)
            else:
                tool.bindings = bindings  # a user-built tool keeps its other credentials

        await db.delete(secret)
        await db.commit()
        return {"deleted": secret_id, "removed_tools": removed_tools}


_TOOL_NAME = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,62}[a-z0-9])?")


def _valid_tool_name(name: str) -> str:
    name = name.strip().lower()
    if not _TOOL_NAME.fullmatch(name):
        raise ConnectError(
            "invalid_name", "a name is 1-64 lowercase letters, digits and dashes, not starting or ending with a dash")
    return name


async def _rename_tools(
    db: AsyncSession, *, org_id: int, tools: list[Tool], renames: dict[str, str], keep: set[int],
    also: frozenset[str] = frozenset(),
) -> None:
    """Rename `tools` per `renames` (old -> new) and every member/invite tool_access naming them.

    `keep` is the secret ids whose own names may collide (the connection being renamed); `also` is a
    new name that must be free even though no tool takes it (that connection's secret name).
    The old names stop resolving; nothing aliases them. A live hub recipe that `uses` an old name
    blocks the rename, because a published version is a contract and is never rewritten."""
    taken = {t.name for t in tools if t.name not in renames} | set((await db.execute(
        select_team_secrets(Secret.name).where(Secret.org_id == org_id, Secret.id.not_in(keep))  # type: ignore[union-attr]
    )).scalars().all())
    if clash := sorted((set(renames.values()) | also) & taken):
        raise ConnectError("name_taken", f"{clash[0]!r} is already used in this team")
    recipes = (await db.execute(select(HubTool).where(
        HubTool.org_id == org_id, HubTool.status.in_(("live", "unchecked"))  # type: ignore[attr-defined]
    ))).scalars().all()
    for r in recipes:
        if used := sorted(set(r.manifest.get("uses") or []) & set(renames)):
            raise ConnectError("name_in_use", (
                f"hub tool {r.name!r} calls {used[0]!r}; publish a version that uses the new name first"))
    for t in tools:
        if t.name in renames:
            t.name = renames[t.name]
    access_renames = {old: new for old, new in renames.items() if is_team_entry(old)}
    if not access_renames:
        return
    for model in (Membership, Invite):
        # No SQL filter on tool_access: "all tools" is stored as JSON null, which IS NOT NULL
        # does not exclude.
        for row in (await db.execute(select(model).where(model.org_id == org_id))).scalars().all():
            if row.tool_access and not access_renames.keys().isdisjoint(row.tool_access):
                row.tool_access = [access_renames.get(n, n) for n in row.tool_access]  # reassign: JSON column


async def rename_connection(*, secret_id: int, name: str, org_id: int) -> dict:
    """Rename a connected account, which renames the tool an agent types: instagram-2 -> instagram-acme.

    The connection's secret and the tools bound to it under its name (the main one and any companion
    `{name}-{suffix}`) move together, in one transaction, through `_rename_tools`."""
    name = _valid_tool_name(name)
    async with session_maker() as db:
        secret = await _owned_connection(secret_id, org_id, db)
        old = secret.name
        if name == old:
            return connection_refresh.connection_view(secret)
        provider = oauth_providers.get(secret.provider) if secret.provider else None
        suffixes = [e["suffix"] for e in (getattr(provider, "extra_tools", ()) or ())]
        tools = list((await db.execute(select(Tool).where(Tool.org_id == org_id))).scalars().all())
        # Only tools this credential actually powers move; an unrelated tool that happens to share
        # the name is the user's own and stays put.
        renames = {
            t.name: name + t.name[len(old):]
            for t in tools
            if t.name in {old, *(f"{old}-{s}" for s in suffixes)}
            and any(b.get("secret_id") == secret.id for b in (t.bindings or []))
        }
        await _rename_tools(db, org_id=org_id, tools=tools, renames=renames, keep={secret.id},
                            also=frozenset({name}))
        secret.name = name
        await db.commit()
        await db.refresh(secret)
        return connection_refresh.connection_view(secret)


async def rename_tool(*, tool_id: int, name: str, org_id: int) -> None:
    """Rename one of the team's own tools from its edit form.

    A connection's main tool renames through its connection, so the secret and companion tools
    follow; otherwise only this tool moves."""
    name = _valid_tool_name(name)
    async with session_maker() as db:
        tools = list((await db.execute(select(Tool).where(Tool.org_id == org_id))).scalars().all())
        tool = next((t for t in tools if t.id == tool_id), None)
        if tool is None or tool.name == name:
            return
        bound = {b.get("secret_id") for b in (tool.bindings or [])}
        connection = (await db.execute(select_team_secrets(Secret.id).where(
            Secret.org_id == org_id, Secret.id.in_(bound), Secret.name == tool.name,  # type: ignore[union-attr]
            or_(Secret.kind == "oauth", Secret.provider != ""),
        ))).scalars().first()
        if connection is None:
            await _rename_tools(db, org_id=org_id, tools=tools, renames={tool.name: name}, keep=set())
            await db.commit()
            return
    await rename_connection(secret_id=connection, name=name, org_id=org_id)


async def run_connection_health(
    *, all_orgs: bool, is_superadmin: bool, org_id: int, client_factory,
) -> dict:
    async with session_maker() as db:
        # On-demand or cron trigger. Refreshes oauth tokens, probes tools, alerts owners. Scoped to the
        # caller's org so a member only ever probes/sees their own org's credentials - EXCEPT a
        # super-admin may pass ?all_orgs=1 to sweep EVERY org.
        if all_orgs:
            if not is_superadmin:
                raise ConnectError("all_orgs_forbidden", "all_orgs requires super-admin")
            return await health.run_all(db, client_factory(), org_id=None)
        return await health.run_all(db, client_factory(), org_id=org_id)


async def list_connection_health(*, org_id: int, visible_ids_for) -> list[dict]:
    async with session_maker() as db:
        rows = (await db.execute(select_team_secrets().where(
            Secret.org_id == org_id))).scalars().all()
        visible = await visible_ids_for(db)
        if visible is not None:  # same visibility rule as /secrets — health mustn't leak hidden keys
            rows = [s for s in rows if s.id in visible]
        # health.needs_reconnect rides along so a credential treg cannot renew announces itself BEFORE
        # it dies. Nothing else surfaces that: it probes green until the moment it stops working.
        return [{**health._view(s), "needs_reconnect": health.needs_reconnect(s)} for s in rows]
