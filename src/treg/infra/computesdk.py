"""ComputeSDK's sandbox read, called with treg's key for the Team resources view. Transport only: an
error carries the status, never the key or the answer."""

from __future__ import annotations

from urllib.parse import quote

import httpx

from ..config import TREG_USER_AGENT

BASE_URL = "https://platform.computesdk.com"
_TIMEOUT = httpx.Timeout(20.0, connect=10.0)


class SandboxReadError(RuntimeError):
    """ComputeSDK refused or could not be reached; `status` is 0 when no answer came."""

    def __init__(self, status: int) -> None:
        super().__init__(f"ComputeSDK answered {status}")
        self.status = status


async def sandbox(client: httpx.AsyncClient, key: str, sandbox_id: str) -> dict:
    try:
        response = await client.get(
            f"{BASE_URL}/api/v1/sandboxes/{quote(sandbox_id, safe='')}",
            headers={"Authorization": f"Bearer {key}", "User-Agent": TREG_USER_AGENT,
                     "Accept": "application/json"}, timeout=_TIMEOUT)
        body = response.json() if response.status_code == 200 else None
    except (httpx.HTTPError, ValueError):
        raise SandboxReadError(0) from None
    if not isinstance(body, dict):
        raise SandboxReadError(response.status_code)
    return body
