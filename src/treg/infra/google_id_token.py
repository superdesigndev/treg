"""Verify a Google ID token (Sign in with Google, One Tap) against Google's published keys."""
from __future__ import annotations

import re
import time
from typing import Any

import httpx
import jwt

KEYS_URL = "https://www.googleapis.com/oauth2/v3/certs"
ISSUERS = ["https://accounts.google.com", "accounts.google.com"]
MAX_TOKEN_CHARS = 8192
REFETCH_AFTER_S = 60.0
DEFAULT_KEYS_TTL_S = 3600.0
CLOCK_SKEW_S = 30

_keys: dict[str, Any] = {}
_fetched_at = float("-inf")
_fresh_until = float("-inf")


class InvalidIdToken(Exception):
    """The token is not Google's, not ours, or no longer valid."""


class KeysUnavailable(Exception):
    """Google's keys could not be read; says nothing about the token."""


def reset() -> None:
    global _keys, _fetched_at, _fresh_until
    _keys, _fetched_at, _fresh_until = {}, float("-inf"), float("-inf")


async def _fetch_keys(client: httpx.AsyncClient) -> None:
    global _keys, _fetched_at, _fresh_until
    try:
        answer = await client.get(KEYS_URL, headers={"Accept": "application/json"}, timeout=5.0)
        answer.raise_for_status()
        keys = {k.key_id: k for k in jwt.PyJWKSet.from_dict(answer.json()).keys if k.key_id}
    except (httpx.HTTPError, ValueError, AttributeError, TypeError, jwt.PyJWTError) as exc:
        raise KeysUnavailable(str(exc)) from exc
    age = re.search(r"max-age=(\d+)", answer.headers.get("cache-control", ""))
    _keys, _fetched_at = keys, time.monotonic()
    _fresh_until = _fetched_at + (float(age.group(1)) if age else DEFAULT_KEYS_TTL_S)


async def _key(client: httpx.AsyncClient, kid: str):
    now = time.monotonic()
    if now >= _fresh_until or (kid not in _keys and now - _fetched_at >= REFETCH_AFTER_S):
        await _fetch_keys(client)
    if kid not in _keys:
        raise InvalidIdToken("unknown key")
    return _keys[kid]


async def verify(client: httpx.AsyncClient, token: str, *, client_id: str) -> dict[str, Any]:
    """The claims of a token Google signed for `client_id`, unexpired."""
    if not token or len(token) > MAX_TOKEN_CHARS:
        raise InvalidIdToken("no token")
    try:
        kid = jwt.get_unverified_header(token).get("kid") or ""
        key = await _key(client, kid)
        return jwt.decode(token, key, algorithms=["RS256"], audience=client_id, issuer=ISSUERS,
                          leeway=CLOCK_SKEW_S, options={"require": ["exp", "iat", "aud", "iss", "sub"]})
    except jwt.PyJWTError as exc:
        raise InvalidIdToken(str(exc)) from exc
