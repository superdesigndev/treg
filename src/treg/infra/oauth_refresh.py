"""HTTP adapter for a provider OAuth token endpoint."""

from __future__ import annotations

import json
import time

import httpx

from ..config import get_settings
from ..domain.connections.refresh import DEFAULT_TOKEN_URI, TokenRejected
from .upstream.ssrf import url_host_is_public


# RFC 6749 section 5.2: the error codes a token endpoint answers with.
_OAUTH_ERROR_CODES = frozenset({
    "invalid_request", "invalid_client", "invalid_grant", "unauthorized_client",
    "unsupported_grant_type", "invalid_scope",
})


def no_access_token_error(answer: object) -> ValueError:
    code = answer.get("error") if isinstance(answer, dict) else None
    if isinstance(code, str) and code in _OAUTH_ERROR_CODES:
        return ValueError(f"token endpoint answer had no access_token: {code}")
    return ValueError("token endpoint answer had no access_token")


def require_success(response: httpx.Response) -> None:
    """`raise_for_status` with no URL in the error: some token endpoints take credentials in the query."""
    try:
        response.raise_for_status()
    except httpx.HTTPStatusError as exc:
        message = f"token endpoint answered {exc.response.status_code}"
        if exc.response.status_code in (400, 401):
            try:
                payload = response.json()
            except (json.JSONDecodeError, UnicodeError):
                payload = None
            code = payload.get("error") if isinstance(payload, dict) else None
            if isinstance(code, str) and code in _OAUTH_ERROR_CODES:
                message += f": {code}"
            raise TokenRejected(message) from None
        raise ValueError(message) from None


async def require_public_token_uri(url: str) -> None:
    if get_settings().proxy_ssrf_check and not await url_host_is_public(url):
        raise ValueError("token endpoint resolves to a non-public address")


class HTTPXOAuthRefreshPort:
    def __init__(self, client: httpx.AsyncClient):
        self.client = client

    async def exchange(self, blob: dict) -> dict:
        """Exchange the refresh_token for a new access token. Returns an updated blob."""
        rt, cid, csec = blob.get("refresh_token"), blob.get("client_id"), blob.get("client_secret")
        if not (rt and cid and csec):
            raise ValueError("oauth secret missing refresh_token / client_id / client_secret")
        # TikTok's token endpoint reads `client_key`; the blob records that at exchange time so a
        # refresh months later still speaks the dialect the grant was minted with.
        cid_param = blob.get("client_id_param") or "client_id"
        token_uri = blob.get("token_uri", DEFAULT_TOKEN_URI)
        grant_type = blob.get("refresh_grant_type") or "refresh_token"
        refresh_param = blob.get("refresh_token_param") or "refresh_token"
        include_client = blob.get("refresh_include_client", True)
        data = {"grant_type": grant_type, refresh_param: rt}
        if include_client:
            data[cid_param] = cid

        # Client authentication must match what the provider demands, same as exchange_code: X and
        # Pinterest REQUIRE HTTP Basic and reject a secret in the body (a 401, surfaced to callers as
        # `502 oauth refresh failed`). The method is recorded in the blob at exchange time; blobs
        # minted before that field existed fall back to body auth, then RETRY once with Basic on a
        # 4xx — and stamp the method that worked so the next refresh skips the dance.
        method = blob.get("token_endpoint_auth_method")
        await require_public_token_uri(token_uri)

        async def _post(basic: bool) -> httpx.Response:
            if (blob.get("refresh_method") or "POST").upper() == "GET":
                return await self.client.get(token_uri, params=data)
            if basic:
                return await self.client.post(token_uri, data=data, auth=(cid, csec))
            body = {**data, "client_secret": csec} if include_client else data
            return await self.client.post(token_uri, data=body)

        tried_basic = method == "client_secret_basic"
        resp = await _post(basic=tried_basic)
        if resp.status_code in (400, 401) and method is None:
            retry = await _post(basic=True)
            if retry.is_success:
                resp, tried_basic = retry, True
        require_success(resp)
        tok = resp.json()
        access = tok.get("access_token")
        if not access:
            raise no_access_token_error(tok)
        new = dict(blob)
        if tried_basic and method is None:  # learned by the retry — remember it for the next refresh
            new["token_endpoint_auth_method"] = "client_secret_basic"
        new["access_token"] = new["token"] = access  # update both common key names
        # Always stamp an expiry (fallback 1h). A provider that omits/nulls expires_in would otherwise
        # leave the token perpetually "unknown expiry" → is_stale True → a live refresh on EVERY call.
        new["expires_at"] = time.time() + float(tok.get("expires_in") or 3600)
        if blob.get("refresh_token_param") == "access_token":
            new["refresh_token"] = access
        elif tok.get("refresh_token"):  # providers may rotate the refresh token
            new["refresh_token"] = tok["refresh_token"]
        return new
