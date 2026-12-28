"""AgentLine's sub-account API, called with treg's main key (team-accounts.md).

Transport only: create a team's sub-account, replace its key, close it, list the events about the
sub-accounts, and read one of a team's numbers with the team's own key. A key AgentLine returns is shown once and never logged; an error carries
the status and AgentLine's error text, never a key.
"""

from __future__ import annotations

from dataclasses import dataclass

import httpx

from ..config import TREG_USER_AGENT

BASE_URL = "https://api.agentline.cloud"
_TIMEOUT = httpx.Timeout(20.0, connect=10.0)


class AccountApiError(RuntimeError):
    """AgentLine refused or could not be reached; `status` is 0 when no answer came."""

    def __init__(self, action: str, status: int, reason: str) -> None:
        super().__init__(f"AgentLine {action} answered {status}: {reason}"[:300])
        self.status = status


class AccountClosed(AccountApiError):
    """The external id belongs to an account already closed for good; it is never reopened."""


@dataclass(frozen=True)
class Opened:
    """`key` is empty when the account already existed: its key cannot be shown again."""

    account_ref: str
    key: str


def _headers(main_key: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {main_key}", "User-Agent": TREG_USER_AGENT,
            "Accept": "application/json"}


def _reason(response: httpx.Response) -> str:
    try:
        body = response.json()
    except ValueError:
        return response.reason_phrase or ""
    detail = body.get("detail") if isinstance(body, dict) else None
    if isinstance(detail, dict):
        detail = detail.get("message") or detail.get("error")
    return str(detail or response.reason_phrase or "")


async def _post(client: httpx.AsyncClient, main_key: str, action: str, path: str,
                payload: dict | None = None) -> httpx.Response:
    try:
        return await client.post(f"{BASE_URL}{path}", json=payload or {}, headers=_headers(main_key),
                                 timeout=_TIMEOUT)
    except httpx.HTTPError as exc:
        raise AccountApiError(action, 0, type(exc).__name__) from None


async def create(client: httpx.AsyncClient, main_key: str, *, external_id: str, name: str) -> Opened:
    """Open a sub-account. One already open under `external_id` answers 409 with its id."""
    response = await _post(client, main_key, "create", "/v1/sub-accounts",
                           {"external_id": external_id, "name": name})
    body = _json(response)
    if response.status_code == 409 and body.get("status") == "closed":
        raise AccountClosed("create", 409, "the account under this external id is closed")
    if response.status_code == 409 and isinstance(body.get("sub_account_id"), str):
        return Opened(account_ref=body["sub_account_id"], key="")
    if response.status_code not in (200, 201) or not isinstance(body.get("api_key"), str) \
            or not isinstance(body.get("sub_account_id"), str):
        raise AccountApiError("create", response.status_code, _reason(response))
    return Opened(account_ref=body["sub_account_id"], key=body["api_key"])


async def rotate(client: httpx.AsyncClient, main_key: str, account_ref: str) -> str:
    """Revoke every key of the sub-account and return a new one."""
    response = await _post(client, main_key, "rotate", f"/v1/sub-accounts/{_ref(account_ref)}/keys/rotate")
    body = _json(response)
    if response.status_code != 200 or not isinstance(body.get("api_key"), str):
        raise AccountApiError("rotate", response.status_code, _reason(response))
    return body["api_key"]


async def close(client: httpx.AsyncClient, main_key: str, account_ref: str) -> dict:
    """Close the sub-account for good: its keys stop working and its numbers are released.
    Closing one already closed answers the same."""
    response = await _post(client, main_key, "close", f"/v1/sub-accounts/{_ref(account_ref)}/close")
    body = _json(response)
    if response.status_code != 200 or body.get("status") != "closed":
        raise AccountApiError("close", response.status_code, _reason(response))
    return body


async def events(client: httpx.AsyncClient, main_key: str, *, limit: int, offset: int) -> list[dict]:
    """One page of the events about every sub-account, newest first, each with its webhook
    `delivery` state."""
    try:
        response = await client.get(f"{BASE_URL}/v1/sub-accounts/events", params={
            "limit": limit, "offset": offset}, headers=_headers(main_key), timeout=_TIMEOUT)
    except httpx.HTTPError as exc:
        raise AccountApiError("events", 0, type(exc).__name__) from None
    page = _json(response).get("events")
    if response.status_code != 200 or not isinstance(page, list):
        raise AccountApiError("events", response.status_code, _reason(response))
    return [event for event in page if isinstance(event, dict)]


async def number(client: httpx.AsyncClient, team_key: str, number_id: str) -> dict:
    """One number of the team's sub-account, as AgentLine answers `GET /v1/numbers/{id}`."""
    try:
        response = await client.get(f"{BASE_URL}/v1/numbers/{_ref(number_id)}",
                                    headers=_headers(team_key), timeout=_TIMEOUT)
    except httpx.HTTPError as exc:
        raise AccountApiError("number", 0, type(exc).__name__) from None
    body = _json(response)
    if response.status_code != 200 or not body:
        raise AccountApiError("number", response.status_code, _reason(response))
    return body


def _json(response: httpx.Response) -> dict:
    try:
        body = response.json()
    except ValueError:
        return {}
    return body if isinstance(body, dict) else {}


def _ref(account_ref: str) -> str:
    # A provider id is used in a path: refuse anything that could add URL syntax.
    if not account_ref or not all(c.isalnum() or c in "-_" for c in account_ref):
        raise AccountApiError("path", 0, "malformed provider id")
    return account_ref
