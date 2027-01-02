"""Catalog endpoint access decisions.

The HTTP router translates this use case. It does not decide how grants, tools, credentials, or
platform service tiers satisfy an endpoint.
"""

from __future__ import annotations

from collections.abc import Sequence

from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

from ... import oauth_providers
from ...config import get_settings
from ...domain import money as ledger
from ...domain.capacity.marks import spends_balance
from ...domain.catalog import store as catalog_store
from ...domain.connections import authorization as connection_authorization
from ...domain.connections.team_secrets import select_team_secrets
from ...domain.governance import access as access_policy
from ...domain.identity.access import Caller
from ...models import CapabilityPin, Secret, Tool
from .resolve import (
    CatalogCredentials,
    _anonymous_offer,
    _anonymous_refusal,
    _catalog_provider_profile,
    _credential_expired,
    _enforce_catalog_status,
    _oauth_billed_provider,
    _pricing,
    billed_row,
    example_estimate_micro,
    _platform_offer,
    _preflight_authorization,
    catalog_own_target,
    own_key_fallback_offered,
    provider_paused,
)
from .authorize import catalog_denial, catalog_exclusion
from .route import RouteOptions, build_plan
from .types import CallFailure, ResolutionFailed


MAX_ACCESS_ENDPOINTS = 50
_OWN_KEY_TIERS = ("tool", "credential")


async def catalog_endpoint_access(
    *, endpoint_id: str, authorization_method: str, caller: Caller, db: AsyncSession,
    credentials: CatalogCredentials | None = None, route: str | None = None,
) -> dict:
    """Return the catalog service tier and authorization that can serve one endpoint, and
    `restricted` where the call would be refused by the member's tool access. `route`: the routed
    tool this one would be asked under."""
    catalog = catalog_store.load()
    endpoint = catalog.by_id.get(endpoint_id)
    if endpoint is None:
        raise ResolutionFailed(
            "unknown_endpoint", status_code=404,
            detail=f"unknown endpoint {endpoint_id!r}",
        )
    if route is None and access_policy.restricted(caller):
        # A direct named call resolves a team tool first. Routed children are catalog-only.
        shadowed = (any(tool.name == endpoint_id for tool in credentials.tools) if credentials is not None else
                    await db.scalar(select(Tool.id).where(Tool.org_id == caller.org_id, Tool.name == endpoint_id)))
        if shadowed:
            return _restricted_access()
    _enforce_catalog_status(endpoint)
    service = endpoint["provider"]
    if oauth_providers.is_paused(service):
        raise provider_paused(service, endpoint_id)
    if endpoint.get("kind") == "routed":
        return await _routed_access(endpoint, caller, catalog, db, credentials, route=route)

    cap = endpoint.get("capability")
    if cap and caller.org_id is not None:
        if credentials is not None:
            pinned = credentials.pins.get(cap)
        else:
            pin = (await db.execute(select(CapabilityPin).where(
                CapabilityPin.org_id == caller.org_id,
                CapabilityPin.capability == cap).order_by(CapabilityPin.id))).scalars().first()
            pinned = pin.provider if pin is not None else None
        if pinned is not None and pinned != service:
            return {
                "tier": "restricted",
                "detail": f"this team pins {cap!r} to {pinned!r}",
            }

    registry_provider = oauth_providers.get(service)
    if registry_provider is None or not registry_provider.base_url:
        return {"tier": "none", "detail": f"{service} isn't proxy-callable yet"}
    try:
        methods = connection_authorization.select_endpoint_methods(
            endpoint, authorization_method,
        )
    except ValueError as exc:
        raise ResolutionFailed(
            "catalog_parameter_invalid", status_code=400, rule="authorization_method",
            detail=str(exc),
        ) from None
    provider = (
        registry_provider.profile_for_authorization(methods[0])
        if authorization_method.strip() and methods else registry_provider
    )
    try:
        tool, secret, method = await catalog_own_target(endpoint, provider, methods, caller, db, credentials)
    except CallFailure as exc:
        if exc.status_code == 403:
            return _restricted_access()
        raise
    if secret is not None and tool is None and (refused := _refused(caller, endpoint, "credential", route)):
        return refused
    if methods:
        if secret is not None:
            specification = connection_authorization.method_spec(registry_provider, method)
            try:
                _preflight_authorization(endpoint, secret, method, specification)
            except ResolutionFailed as exc:
                if exc.status_code != 428:
                    raise
                return _missing_access(endpoint, registry_provider, provider, (method,), service, existing=True)
            _catalog_provider_profile(endpoint, registry_provider.profile_for_authorization(method))
            access = await _own_key_access(endpoint, caller, db, tool or secret, credentials)
            return {**access, "authorization_method": method}
    else:
        provider = _catalog_provider_profile(endpoint, provider)
        if tool is not None or secret is not None:
            direct = await _own_key_access(endpoint, caller, db, tool or secret, credentials)
            if (direct["tier"] in _OWN_KEY_TIERS and not direct.get("metered")
                    and _metered_own_key_fallback(endpoint, provider, caller)):
                direct["fallback"] = True
            return direct

    refused = _refused(caller, endpoint, "platform", route)
    anonymous = _anonymous_offer(endpoint, caller.org)
    if anonymous is not None:
        if refused:
            return refused
        return {
            "tier": "anonymous",
            "metered": False,
            "detail": "no provider key needed — the verified public upstream route is free",
            "estimated_cost_micro": 0,
            "estimated_cost_usd": 0,
        }

    cost = _platform_offer(endpoint, provider, caller.org)
    if cost is not None:
        if refused:
            return refused
        # The number is the honest per-call price at the DEFAULT page size — a `per_result`
        # endpoint costs more or less depending on how many rows the caller asks for, so it is "~".
        estimate = example_estimate_micro(endpoint, {}, b"")
        low = cost.get("usd_min")  # a price table: the figure depends on model/resolution/duration
        if isinstance(low, (int, float)) and low < ledger.usd(estimate):
            price = (f"${low:g}-${ledger.usd(estimate):g} by model, resolution and duration (the "
                     f"matching rate-card row is held; you pay the provider's reported cost, which "
                     f"can exceed it)" if cost.get("settle") == "usage" else
                     f"${low:g}-${ledger.usd(estimate):g} by model, resolution and duration (reserved "
                     f"at the table row your request matches)")
        elif isinstance(cost.get("display_usd"), (int, float)) and cost.get("display_unit"):
            price = f"${cost['display_usd']:g}/{cost['display_unit']}"
        else:
            price = f"~${ledger.usd(estimate):g}/call"
        return {
            "tier": "platform",
            "metered": spends_balance(str(cost.get("type") or "per_call")),
            "detail": (f"no key needed — uses treg's {service} key, {price} "
                       f"from your team balance (treg balance)"),
            "estimated_cost_micro": estimate,
            "estimated_cost_usd": ledger.usd(estimate),
            **({"estimated_cost_usd_min": low} if isinstance(low, (int, float)) else {}),
        }
    return _missing_access(endpoint, registry_provider, provider, methods, service, org=caller.org)


async def catalog_endpoints_access(
    *, endpoint_ids: Sequence[str], caller: Caller, db: AsyncSession,
) -> dict[str, dict]:
    """Summarize the default authorization for at most MAX_ACCESS_ENDPOINTS IDs."""
    if len(endpoint_ids) > MAX_ACCESS_ENDPOINTS:
        raise ValueError(f"at most {MAX_ACCESS_ENDPOINTS} endpoint IDs are supported")
    if not endpoint_ids:
        return {}
    credentials = await CatalogCredentials.load(db, caller.org_id)
    await db.commit()
    results = {}
    for endpoint_id in dict.fromkeys(endpoint_ids):
        try:
            access = await catalog_endpoint_access(
                endpoint_id=endpoint_id, authorization_method="", caller=caller, db=db, credentials=credentials,
            )
        except CallFailure:
            access = {"tier": "none"}
        tier = access["tier"]
        results[endpoint_id] = {
            "tier": tier,
            "metered": access.get("metered", False),
            **({"fallback": True} if tier in _OWN_KEY_TIERS and access.get("fallback") else {}),
            **({"own_key": access["own_key"]} if tier == "routed" else {}),
        }
    return results


def _metered_own_key_fallback(endpoint: dict, provider, caller: Caller) -> bool:
    """Whether an unmetered direct own-key call can fall back to a metered platform call."""
    if not get_settings().own_key_fallback or getattr(caller.org, "own_key_fallback_disabled", False):
        return False
    if not own_key_fallback_offered(endpoint["id"], caller.org):
        return False
    if _refused(caller, endpoint, "platform", None):
        return False   # the second call, on treg's key, would be refused
    cost = _platform_offer(endpoint, provider, caller.org)
    return cost is not None and spends_balance(str(cost.get("type") or "per_call"))


async def _routed_access(
    endpoint: dict, caller: Caller, catalog, db: AsyncSession, credentials: CatalogCredentials | None,
    *, route: str | None = None,
) -> dict:
    if detail := catalog_exclusion(caller, endpoint):
        return {"tier": "restricted", "detail": detail}
    route = route or endpoint["id"]
    options = RouteOptions.from_headers(lambda key: None)
    if credentials is None and access_policy.restricted(caller):
        credentials = await CatalogCredentials.load(db, caller.org_id)
    plan = await build_plan(
        endpoint, dict(endpoint.get("test_request", {}).get("body") or {}), caller, options, credentials=credentials,
        route=route,
    )
    if not plan.candidates:
        contract = catalog.contracts.get(endpoint.get("capability") or "")
        for variant in (contract.identity if contract else []):
            trial = await build_plan(
                endpoint, {key: "example" for key in variant}, caller, options, credentials=credentials,
                route=route,
            )
            if trial.candidates or any(item.get("access") for item in trial.dropped):
                plan = trial
            if trial.candidates:
                break
    if not plan.candidates:
        # a placeholder value cannot reach a child gated on a real one (a derive on a known board
        # system): ask with each child's own verified test identity too
        for child_id in endpoint.get("routed_children") or []:
            adapter = catalog.adapters.get(child_id)
            sample = dict(getattr(adapter, "test_identity", None) or {})
            if not sample:
                continue
            trial = await build_plan(endpoint, sample, caller, options, credentials=credentials, route=route)
            if trial.candidates or any(item.get("access") for item in trial.dropped):
                plan = trial
            if trial.candidates:
                break
    if not plan.candidates:
        if denial := next((item["why"] for item in plan.dropped if item.get("access")), None):
            return {"tier": "restricted", "detail": denial}
        return {
            "tier": "none",
            "detail": (
                "no provider can serve any identity shape of this job for your team right now"
            ),
            "dropped": plan.dropped,
        }
    first = plan.candidates[0]
    how = (
        "your registered tool" if first.tier == "tool" else
        "your own credential" if first.tier == "credential" else
        "a verified public upstream route, no provider key" if first.tier == "anonymous" else
        f"treg's {first.endpoint['provider']} key, ~${(first.price_micro or 0) / 1e6:g}"
    )
    dropped_note = ""
    if plan.dropped:
        dropped_note = (
            "; for this {" + ", ".join(plan.variant) + "} example, not usable: "
            + ", ".join(
                f"{item['endpoint_id']} ({item['why']})" for item in plan.dropped
            )
        )
    own_key = False
    metered = False
    for candidate in plan.candidates:
        if candidate.exhausted:
            continue
        if candidate.tier == "platform":
            metered |= bool(candidate.price_micro)
        elif candidate.tier in _OWN_KEY_TIERS:
            if credentials is None:
                credentials = await CatalogCredentials.load(db, caller.org_id)
            try:
                access = await catalog_endpoint_access(
                    endpoint_id=candidate.endpoint["id"], authorization_method="",
                    caller=caller, db=db, credentials=credentials, route=route,
                )
            except CallFailure:
                continue
            own_key |= access["tier"] in _OWN_KEY_TIERS
            metered |= access.get("metered", False)
    return {
        "tier": "routed",
        "metered": metered,
        "own_key": own_key,
        "detail": (
            f"routed — {len(plan.candidates)} providers callable now; first: "
            f"{first.endpoint['id']} on {how} (send {{{', '.join(first.variant)}}})"
            + dropped_note
        ),
        "plan": [candidate.view() for candidate in plan.candidates],
        "dropped": plan.dropped,
    }


def _refused(caller: Caller, endpoint: dict, tier: str, route: str | None) -> dict | None:
    detail = catalog_denial(caller, endpoint, tier, route)
    return {"tier": "restricted", "detail": detail} if detail else None


def _restricted_access() -> dict:
    return {
        "tier": "restricted",
        "detail": "a registered tool exists but your access is restricted — ask an admin",
    }


async def _own_key_access(
    endpoint: dict, caller: Caller, db: AsyncSession, target: Tool | Secret,
    credentials: CatalogCredentials | None,
) -> dict:
    if isinstance(target, Secret):
        tier = "credential"
        source = f"{endpoint['provider']} credential (no tool needed)"
        secrets = {target.id: target}
    else:
        tier = "tool"
        source = f"registered {target.name!r} tool"
        ids = {binding["secret_id"] for binding in target.bindings or [] if binding.get("secret_id") is not None}
        if credentials is not None:
            secrets = {sid: credentials.secrets[sid] for sid in ids if sid in credentials.secrets}
        elif ids:
            rows = (await db.execute(select_team_secrets().where(
                Secret.org_id == caller.org_id, Secret.id.in_(ids),
            ))).scalars()
            secrets = {row.id: row for row in rows}
        else:
            secrets = {}
        if len(secrets) != len(ids):
            return {"tier": "none", "detail": "a bound secret is missing"}
    for bound in secrets.values():
        if oauth_providers.is_paused(bound.provider):
            raise provider_paused(bound.provider, endpoint["id"])
        if _credential_expired(bound):
            return {"tier": "none", "detail": "a connected credential has expired — reconnect it"}
    billed = _oauth_billed_provider(secrets)
    note = ""
    if billed:
        row = billed_row(billed, endpoint, (endpoint.get("method") or "GET").upper())
        estimate = _pricing(row, {}).estimate_micro
        price = f"~${ledger.usd(estimate):g}/call: " if estimate else ""
        note = f" — metered from the team balance ({price}{billed.service} bills treg's app per use)"
    return {
        "tier": tier,
        "metered": billed is not None,
        "detail": f"will use this org's {source}{note}",
    }


def _missing_access(
    endpoint: dict, registry_provider, provider, methods: tuple[str, ...], service: str,
    *, existing: bool = False, org=None,
) -> dict:
    specification = (
        connection_authorization.method_spec(registry_provider, methods[0]) if methods else None
    )
    capability = connection_authorization.connect_capability(
        registry_provider, endpoint, specification,
    )
    public = getattr(registry_provider, "auth_kind", "") == "public"
    connect = "" if public else f"treg connections connect --provider {service}"
    if capability and not public:
        connect += f" --capability {capability}"
    hint = (
        f"connect with: {connect}" if not provider.uses_pasted_secret else
        f"connect with: {connect}, or treg secret add {service} …"
    )
    detail = (
        f"{endpoint['id']} {_anonymous_refusal(endpoint, org)}" if public else
        f"the connected {service} authorization needs more access — reconnect with: {connect}"
        if existing else f"no {service} credential in this org yet — {hint}"
    )
    if endpoint.get("platform_blocked") and not public and not existing:
        detail += f"; treg's own key cannot serve it: {endpoint['platform_blocked']}"
    return {
        "tier": "none",
        "authorization_method": methods[0] if methods else "",
        "connect_capability": capability,
        "connect_command": connect,
        "action_label": (
            connection_authorization.action_label(specification, capability)
            if specification else ""
        ),
        "missing_message": specification.missing_message if specification else "",
        "detail": detail,
    }
