"""HTTP adapter for the initial OAuth token exchange."""

from __future__ import annotations

import time

import httpx

from . import credential_cipher
from .oauth_refresh import no_access_token_error, require_public_token_uri, require_success


class HTTPXOAuthExchangePort:
    def __init__(self, client: httpx.AsyncClient):
        self.client = client

    async def exchange_code(self, pending, code: str) -> dict:
        """Trade an authorization code for the provider's durable token shape."""
        client_secret = await credential_cipher.unseal(pending.client_secret, org_id=pending.org_id)
        client_id_param = getattr(pending, "client_id_param", "") or "client_id"
        data = {
            "code": code,
            client_id_param: pending.client_id,
            "redirect_uri": pending.redirect_uri,
            "grant_type": "authorization_code",
        }
        if pending.code_verifier:
            data["code_verifier"] = pending.code_verifier
        kwargs: dict = {}
        if pending.token_endpoint_auth_method == "client_secret_basic":
            kwargs["auth"] = (pending.client_id, client_secret)
        else:
            data["client_secret"] = client_secret
        await require_public_token_uri(pending.token_uri)
        response = await self.client.post(pending.token_uri, data=data, **kwargs)
        require_success(response)
        token = response.json()
        access = token.get("access_token")
        if not access:
            raise no_access_token_error(token)
        blob = {
            "access_token": access,
            "token": access,
            "refresh_token": token.get("refresh_token"),
            "client_id": pending.client_id,
            "client_secret": client_secret,
            "token_uri": pending.token_uri,
            "expires_at": time.time() + float(token.get("expires_in") or 3600),
        }
        if isinstance(token.get("scope"), str):
            blob["reported_scope"] = token["scope"]
        if client_id_param != "client_id":
            blob["client_id_param"] = client_id_param
        if (pending.token_endpoint_auth_method
                and pending.token_endpoint_auth_method != "client_secret_post"):
            blob["token_endpoint_auth_method"] = pending.token_endpoint_auth_method
        style = getattr(pending, "long_lived_exchange_style", "")
        if style == "instagram":
            return await self._extend_instagram_token(blob)
        if getattr(pending, "long_lived_exchange", False):
            return await self._extend_meta_token(blob)
        return blob

    async def _extend_instagram_token(self, blob: dict) -> dict:
        response = await self.client.get(
            "https://graph.instagram.com/access_token",
            params={
                "grant_type": "ig_exchange_token",
                "client_secret": blob["client_secret"],
                "access_token": blob["access_token"],
            },
        )
        require_success(response)
        token = response.json()
        access = token.get("access_token")
        if not access:
            raise no_access_token_error(token)
        return {
            **blob,
            "access_token": access,
            "token": access,
            "refresh_token": access,
            "token_uri": "https://graph.instagram.com/refresh_access_token",
            "refresh_method": "GET",
            "refresh_grant_type": "ig_refresh_token",
            "refresh_token_param": "access_token",
            "refresh_include_client": False,
            "expires_at": time.time() + float(token.get("expires_in") or 5_184_000),
        }

    async def _extend_meta_token(self, blob: dict) -> dict:
        response = await self.client.get(
            blob["token_uri"],
            params={
                "grant_type": "fb_exchange_token",
                "client_id": blob["client_id"],
                "client_secret": blob["client_secret"],
                "fb_exchange_token": blob["access_token"],
            },
        )
        if response.status_code != 200:
            return blob
        token = response.json()
        access = token.get("access_token")
        if not access:
            return blob
        return {
            **blob,
            "access_token": access,
            "token": access,
            "expires_at": (
                time.time() + float(token["expires_in"])
                if token.get("expires_in") else None
            ),
        }
