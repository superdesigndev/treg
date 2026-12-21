"""The team's own sub-account at a provider with team accounts: opened lazily, its key held for
one call (docs/context/architecture/team-accounts.md).

Every step that talks to the provider or to KMS runs with no database session open: a short
session reads or claims the row, the provider call and the sealing run outside it, and another
short session records the result under the claim's lease.
"""

from __future__ import annotations

import logging
from typing import Protocol

import httpx
from sqlalchemy.exc import IntegrityError

from ..config import get_settings, platform_setting_name
from ..domain import money as ledger
from ..domain import team_accounts
from ..infra import agentline_accounts, credential_cipher
from ..infra.db import session_maker
from .call.types import CallFailure, GatewayFailed

log = logging.getLogger("treg.team_accounts")


class _AccountApi(Protocol):
    async def create(self, client: httpx.AsyncClient, main_key: str, *, external_id: str,
                     name: str) -> agentline_accounts.Opened: ...

    async def rotate(self, client: httpx.AsyncClient, main_key: str, account_ref: str) -> str: ...


# The providers whose sub-account API treg drives, by service name.
_APIS: dict[str, _AccountApi] = {"agentline": agentline_accounts}  # type: ignore[dict-item]

_OPENING_RETRY_S = 5


def _needs_credit(provider: str) -> CallFailure:
    return CallFailure("team_account_needs_credit", status_code=402, detail={
        "error": "team_account_needs_credit",
        "message": (f"{provider} on treg's key needs credit on your team's balance before treg opens "
                    "your team's account there; add credit and retry. Nothing was charged."),
    })


def _opening(provider: str) -> CallFailure:
    return CallFailure("team_account_opening", status_code=503, retry_after_s=_OPENING_RETRY_S, detail={
        "error": "team_account_opening",
        "message": (f"treg is opening your team's {provider} account; retry in a few seconds. "
                    "Nothing was charged."),
    })


def _unavailable(provider: str, why: str) -> GatewayFailed:
    return GatewayFailed("team_account_unavailable", status_code=503, retry_after_s=30, detail={
        "error": "team_account_unavailable",
        "message": f"your team's {provider} account on treg's key is unavailable right now ({why}); "
                   "nothing was charged, retry later",
    })


async def hold_key_for_call(org_id: int, provider: str, client: httpx.AsyncClient, *,
                            on_allowance: bool = False) -> None:
    """Hold the team's key at `provider` for the current call, opening the team's account first
    when it has none. Only a team with credit gets one opened: money on its balance, or the money
    allowance (`on_allowance`), which keeps its balance in a standing hold. Raises a typed refusal
    otherwise; no money is held yet, so a refusal leaves nothing to release."""
    key = await key_for(org_id, provider, client, may_open=True, on_allowance=on_allowance)
    credential_cipher.hold_team_key(provider, key)


async def key_for(org_id: int, provider: str, client: httpx.AsyncClient | None, *,
                  may_open: bool, on_allowance: bool = False) -> str:
    """The team's key at `provider`. With `may_open` and a client, a team with credit that has no
    account yet gets one opened; the async worker passes neither and only reads."""
    async with session_maker() as db:
        row = await team_accounts.current(db, org_id, provider)
        sealed = row.sealed_key if row is not None and row.status == team_accounts.ACTIVE else ""
        status = row.status if row is not None else ""
        claim = None
        if not sealed and status in ("", team_accounts.OPENING) and may_open and client is not None:
            if not on_allowance and await ledger.balance_of(db, org_id) <= 0:
                raise _needs_credit(provider)
            try:
                claim = await team_accounts.claim(db, org_id, provider)
                await db.commit()
            except IntegrityError:
                # A concurrent first call inserted the team's row first; it is opening it.
                await db.rollback()
                raise _opening(provider) from None
    if sealed:
        try:
            return await credential_cipher.unseal(sealed, org_id=org_id)
        except Exception as exc:  # noqa: BLE001 - a KMS or key failure is treg's, never the caller's
            log.error("team account key of org %s at %s could not be opened: %s",
                      org_id, provider, type(exc).__name__)
            raise _unavailable(provider, "its key could not be opened") from None
    if status in (team_accounts.CLOSING, team_accounts.CLOSED):
        raise _unavailable(provider, "it is being closed")
    if not may_open or client is None:
        raise _unavailable(provider, "the team has no account there yet")
    if claim is None:
        raise _opening(provider)
    return await _open(org_id, provider, claim, client)


async def _open(org_id: int, provider: str, claim: team_accounts.Claim,
                client: httpx.AsyncClient) -> str:
    api = _APIS.get(provider)
    main_key = get_settings().platform_credential(platform_setting_name(provider), None)
    if api is None or not main_key:
        await _give_up(claim)
        raise _unavailable(provider, "treg's main account is not configured here")
    try:
        account_ref = claim.account_ref
        key = ""
        if not account_ref:
            opened = await api.create(client, main_key, external_id=claim.external_id,
                                      name=f"treg team {org_id}")
            account_ref, key = opened.account_ref, opened.key
            async with session_maker() as db:
                await team_accounts.note_account_ref(db, claim, account_ref)
                await db.commit()
        if not key:
            # Opened by an earlier attempt that never stored the key: the provider shows a key
            # once, so a new one replaces it. Nothing ever held the old one.
            key = await api.rotate(client, main_key, account_ref)
        sealed = await credential_cipher.seal(key, org_id=org_id)
    except agentline_accounts.AccountApiError as exc:
        log.warning("opening the %s account of org %s failed: %s", provider, org_id, exc)
        await _give_up(claim)
        raise _unavailable(provider, "the provider refused to open it") from None
    except Exception as exc:  # noqa: BLE001 - KMS or the database; the next attempt rotates the key
        log.error("opening the %s account of org %s failed: %s", provider, org_id, type(exc).__name__)
        await _give_up(claim)
        raise _unavailable(provider, "it could not be opened") from None
    try:
        async with session_maker() as db:
            stored = await team_accounts.activate(db, claim, account_ref=account_ref, sealed_key=sealed)
            await db.commit()
    except Exception as exc:  # noqa: BLE001 - the lease runs out; the next attempt rotates the key
        log.error("storing the %s account of org %s failed: %s", provider, org_id, type(exc).__name__)
        raise _unavailable(provider, "it could not be stored") from None
    if not stored:
        # Another process took the lease over; it will replace this key with its own.
        raise _opening(provider)
    log.info("opened the %s account of org %s", provider, org_id)
    return key


async def _give_up(claim: team_accounts.Claim) -> None:
    try:
        async with session_maker() as db:
            await team_accounts.give_up(db, claim)
            await db.commit()
    except Exception:  # noqa: BLE001 - the lease runs out on its own
        log.warning("could not release the team account lease of row %s", claim.row_id)
