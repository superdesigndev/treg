"""Which treg-owned account serves one platform call.

A provider can sit behind several treg-owned accounts (`TREG_PLATFORM_ACCOUNTS`, one
`config.PlatformSlot` each). The rules, in order:

1. A call on something an account owns (an async task, its result, a managed resource) uses that
   account: the object exists nowhere else. An owner row without a slot predates pools and lives on
   the primary account.
2. Otherwise an account not out of capacity whose rate bucket would make the call wait least; ties
   rotate per provider. Only the accounts that serve the endpoint count (`serving`): an account
   that lists its endpoints serves those alone, and an endpoint no account lists is served by the
   accounts without a list. A provider that issues one key per product is configured this way. An account the sweep read below its drain mark is passed over while another
   is not. This one is chosen right before the relay (or before the reserve, by a call that takes
   its fair-share place there), not during resolution, so the choice and the
   token it takes happen in one step.

The primary account's credentials are the deployment's own fields, so a call on it carries no
account and smooths in the provider's own bucket: a provider with one account behaves as before.
Capacity is per account: each further account has its own locks and sweep reading
(`capacity_slot`). Sync and I/O-free: resolution calls `pinned` while it holds its session.
"""

from __future__ import annotations

import itertools
import logging
import random

from ... import oauth_providers
from ...config import PRIMARY_SLOT, get_settings, platform_setting_name
from ...domain.capacity.fair_share import fair_share
from ...domain.capacity.marks import spends_balance
from ...domain.capacity.view import view as capacity_view
from ...infra.upstream.limiter import limiter
from .types import ResolutionFailed

log = logging.getLogger("treg.call")

# Per provider, so one provider's calls never skew another's. Each process starts at a random
# point, so at low traffic across several workers the calls do not all land on the primary.
_rotation: dict[str, itertools.count] = {}


def check_accounts() -> None:
    """Refuse to start on an account the call path could not use: one behind a provider with no
    primary key (the primary is the serving switch, so the provider is off), a provider without a
    pasted platform key, or an account missing its provider's paired credential (pairing it with
    the primary's half is a pair the provider rejects). Every process that serves or polls platform
    calls runs this: the API at app creation, `treg-worker` before any command."""
    settings = get_settings()
    for service, accounts in settings.platform_extra_accounts().items():
        provider = oauth_providers.get(service)
        if provider is None or not provider.uses_pasted_secret:
            raise RuntimeError(f"TREG_PLATFORM_ACCOUNTS names {service!r}, which has no platform key")
        if not settings.platform_slots(service):
            raise RuntimeError(f"TREG_PLATFORM_ACCOUNTS adds {service} accounts, but "
                               f"TREG_{platform_setting_name(service).upper()} is not set")
        paired = provider.platform_extra_setting if provider.needs_extra_credential else ""
        for slot in accounts:
            if paired and not slot.value(paired):
                raise RuntimeError(f"TREG_PLATFORM_ACCOUNTS {service}/{slot.slot} must name {paired}")
    _warn_on_named_accounts(settings)


def _warn_on_named_accounts(settings) -> None:
    """Warn, without refusing to start, where the catalog's `platform_account` names and the
    configured accounts disagree: the catalog is public and the accounts are private, so neither
    may block a deploy. Both sides fail closed: a row whose account is not configured is refused,
    and an account no row names serves nothing."""
    for service, named in _named_accounts().items():
        slots = settings.platform_slots(service)
        if not slots:
            continue
        configured = {s.slot for s in slots}
        missing = sorted(named - configured)
        if missing:
            log.warning("catalog rows of %s name treg accounts that TREG_PLATFORM_ACCOUNTS does not "
                        "configure; their calls are refused: %s", service, ", ".join(missing))
        unused = sorted(configured - named - {PRIMARY_SLOT})
        if unused:
            log.warning("TREG_PLATFORM_ACCOUNTS %s accounts that no catalog row names serve nothing: %s",
                        service, ", ".join(unused))


def _named_accounts() -> dict[str, frozenset[str]]:
    from ...domain.catalog import store as catalog_store

    return catalog_store.load().platform_accounts()


def account_of(endpoint_id: str | None) -> str | None:
    """The treg account the catalog row names (`platform_account`), or None."""
    if endpoint_id is None:
        return None
    from ...domain.catalog import store as catalog_store

    return (catalog_store.load().by_id.get(endpoint_id) or {}).get("platform_account")


def bindings(service: str, slot: str | None, endpoint_id: str | None) -> list[dict]:
    """The platform bindings of one call on `slot`. On a provider with team accounts they inject
    the calling team's own sub-account key, except on a row the main account serves (it names
    `platform_account: primary`)."""
    provider = oauth_providers.get(service)
    main_account = bool(provider and provider.team_accounts and account_of(endpoint_id) == PRIMARY_SLOT)
    return oauth_providers.platform_bindings(provider, slot, main_account=main_account)


def serving(service: str, endpoint_id: str | None) -> tuple:
    """The provider's configured accounts that may serve `endpoint_id`, the primary first. A row
    naming its account is served by that account alone. A provider whose rows name accounts never
    pools: its other rows are served by the primary alone. Any other provider pools every account.
    Empty without a primary key, or when the named account is not configured. No endpoint (`None`)
    means every account."""
    slots = get_settings().platform_slots(service)
    if endpoint_id is None or not slots:
        return slots
    named = account_of(endpoint_id)
    if named is None and service in _named_accounts():
        named = PRIMARY_SLOT
    if named is None:
        return slots
    return tuple(s for s in slots if s.slot == named)


def unconfigured(service: str, endpoint_id: str) -> str | None:
    """The account the row names when the provider is on but that account is not configured: the
    call is refused, never sent on another account's key."""
    named = account_of(endpoint_id)
    if named and get_settings().platform_slots(service) and not serving(service, endpoint_id):
        return named
    return None


def _labels(service: str, endpoint_id: str | None = None) -> list[str]:
    """The labels of the accounts serving `endpoint_id`, the primary first. A provider with no key
    at all answers `primary`, and a row naming an account that is not configured answers that
    account: either way the binding finds no credential and the relay refuses the injection."""
    labels = [s.slot for s in serving(service, endpoint_id)]
    return labels or [account_of(endpoint_id) or PRIMARY_SLOT]


def probe_slot(service: str, endpoint_id: str) -> str:
    """The account a capacity probe goes to when every account serving the endpoint is out: the
    first of them, so the probe never asks an account that cannot serve the endpoint."""
    return _labels(service, endpoint_id)[0]


def pinned(service: str, *, owners: tuple[str | None, ...] = (), endpoint_id: str | None = None) -> str | None:
    """The account this call must use, or None when more than one may serve it (`assign` picks one
    right before the relay). `owners` are the key slots of the rows the call acts on."""
    slots = _labels(service)
    if owners:
        wanted = {owner or PRIMARY_SLOT for owner in owners}
        if len(wanted) > 1:
            raise ResolutionFailed("platform_account_split", status_code=409, detail={
                "error": "platform_account_split",
                "message": (f"this call names {service} objects created on different treg accounts, "
                            "and no one account holds them all; nothing was charged"),
            })
        if not wanted <= set(slots):
            settings = get_settings()
            if settings.platform_slots(service) and service in settings.platform_extra_accounts():
                raise ResolutionFailed("platform_account_retired", status_code=410, detail={
                    "error": "platform_account_retired",
                    "message": (f"this {service} object was created on a treg account that can no "
                                "longer serve it; nothing was charged"),
                })
            # This process holds no further accounts for the provider at all, or not even its
            # primary: more likely an environment that lost them than an account an operator
            # retired, so it is not final (the async worker retries rather than releasing).
            raise ResolutionFailed("platform_account_unavailable", status_code=503, detail={
                "error": "platform_account_unavailable",
                "message": (f"the treg account that holds this {service} object is not configured "
                            "here right now; nothing was charged, retry later"),
            })
        return wanted.pop()
    missing = unconfigured(service, endpoint_id) if endpoint_id else None
    if missing:
        raise ResolutionFailed("platform_account_unavailable", status_code=503, detail={
            "error": "platform_account_unavailable",
            "message": (f"the treg {service} account that serves {endpoint_id} is not configured "
                        "here right now; nothing was charged, retry later"),
        })
    slots = _labels(service, endpoint_id)
    return slots[0] if len(slots) == 1 else None


def capacity_slot(slot: str | None) -> str | None:
    """How the capacity domain names an account: the primary is the provider's own account (its
    buckets, locks and sweep reading carry no suffix), a further account is its label."""
    return None if slot in (None, PRIMARY_SLOT) else slot


def capacity_key(service: str, slot: str | None) -> str:
    """The provider-wide capacity key of this account: the provider's own name for the primary."""
    cap = capacity_slot(slot)
    return f"{service}#{cap}" if cap else service


def exhausted(service: str, endpoint_id: str, slot: str | None, *, metered: bool = True) -> bool:
    return capacity_view.is_exhausted(service, endpoint_id, capacity_slot(slot), metered=metered)


def all_exhausted(service: str, endpoint_id: str, *, metered: bool = True) -> bool:
    """No account serving this endpoint can serve it now."""
    return all(exhausted(service, endpoint_id, slot, metered=metered) for slot in _labels(service, endpoint_id))


def assign(mk) -> None:
    """Give a platform call that resolution left open (`mk.key_slot is None`) its account: the
    one not out of capacity with a free concurrency place (`fair_share`) whose smoothing bucket
    would wait least, ties rotating per provider.
    The caller takes that bucket's token before it next awaits, so a burst arriving together
    spreads instead of every call reading the same idle account."""
    if mk.key_slot is not None:
        return
    metered = spends_balance(mk.cost_type)
    labels = _labels(mk.provider, mk.endpoint_id)
    able = [slot for slot in labels if not exhausted(mk.provider, mk.endpoint_id, slot, metered=metered)]
    full = [slot for slot in able
            if not capacity_view.is_low(mk.provider, capacity_slot(slot), metered=metered)]
    slots = full or able or labels
    pool, _ = capacity_view.concurrency_pool(mk.provider, mk.endpoint_id)
    start = next(_rotation.setdefault(mk.provider, itertools.count(random.randrange(1 << 16)))) % len(slots)
    mk.key_slot = min(slots[start:] + slots[:start],
                      key=lambda slot: (fair_share.queued(capacity_key(pool, slot)),
                                        _wait_s(mk.provider, mk.endpoint_id, slot)))
    mk.tool.bindings = bindings(mk.provider, mk.key_slot, mk.endpoint_id)


def rate_bucket(service: str, endpoint_id: str, slot: str | None) -> tuple[str, int, float] | None:
    """The smoothing bucket of this account."""
    return capacity_view.rate_bucket(service, endpoint_id, capacity_slot(slot))


def _wait_s(service: str, endpoint_id: str, slot: str) -> float:
    bucket = rate_bucket(service, endpoint_id, slot)
    return limiter.pending_wait_s(*bucket) if bucket else 0.0
