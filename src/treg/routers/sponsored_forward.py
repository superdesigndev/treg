"""The main service's half of a sponsored call: `/call/<endpoint_id>:free` goes to the sponsored
service before any authentication, team or money read here, and its answer comes back as sent
(docs/context/architecture/policy-extensions.md, "Forwarding")."""
from __future__ import annotations

import logging

import httpx
from fastapi.responses import JSONResponse
from starlette.requests import Request

from .. import call_variant, client_ip, policy
from ..config import get_settings
from .sponsored import CLIENT_ASN_HEADER, CLIENT_IP_HEADER, FORWARD_HEADER

PREFIX = "/call/"
_PREFIX_BYTES = PREFIX.encode()
_ANSWER_MARGIN_S = 15.0
_CONNECT_S = 3.0
_POOL_S = 2.0
_HOP_BY_HOP = frozenset({b"connection", b"keep-alive", b"proxy-connection", b"proxy-authenticate",
                         b"proxy-authorization", b"te", b"trailer", b"transfer-encoding", b"upgrade"})
_NOT_SENT_ON = _HOP_BY_HOP | {b"host", FORWARD_HEADER.lower().encode(),
                              CLIENT_IP_HEADER.lower().encode(), CLIENT_ASN_HEADER.lower().encode()}
# The ASGI server adds its own.
_NOT_RELAYED = _HOP_BY_HOP | {b"date", b"server"}
_log = logging.getLogger("treg")


class _ClientGone(Exception):
    pass


def client() -> httpx.AsyncClient:
    """The one client every forward of this process shares."""
    s = get_settings()
    return httpx.AsyncClient(
        trust_env=False,
        timeout=httpx.Timeout(s.call_timeout_s + _ANSWER_MARGIN_S, connect=_CONNECT_S, pool=_POOL_S),
        limits=httpx.Limits(max_keepalive_connections=s.upstream_max_keepalive_connections,
                            max_connections=s.upstream_max_connections),
    )


class SponsoredForwardMiddleware:
    """Pure ASGI, ahead of the `/call/` route: a request whose path names no call variant passes
    through untouched."""

    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or not scope["path"].startswith(PREFIX):
            return await self.app(scope, receive, send)
        raw_path = scope.get("raw_path") or scope["path"].encode()
        _, sep, raw_rest = raw_path.partition(_PREFIX_BYTES)
        if not sep or (b":" not in raw_rest and b"%3" not in raw_rest):
            return await self.app(scope, receive, send)
        rest = raw_rest.decode("ascii", "replace")
        try:
            endpoint_id, variant = call_variant.split(rest)
        except call_variant.UnknownVariant as exc:
            return await _refuse(scope, receive, send, 400, "unknown_call_variant", str(exc), rest)
        if variant is None:
            return await self.app(scope, receive, send)
        base = get_settings().sponsored_forward_url.rstrip("/")
        if not base:
            return await _refuse(scope, receive, send, 400, "sponsored_not_offered",
                                 policy.SPONSOR_NOT_OFFERED.message, endpoint_id)
        await _forward(scope, receive, send, f"{base}{PREFIX}{endpoint_id}", endpoint_id)


async def _forward(scope, receive, send, url: str, endpoint_id: str) -> None:
    request = Request(scope)
    headers = [(name, value) for name, value in scope["headers"] if name.lower() not in _NOT_SENT_ON]
    headers += [(FORWARD_HEADER.encode(), get_settings().sponsored_forward_token.encode()),
                (CLIENT_IP_HEADER.encode(), client_ip.of(request).encode("ascii", "replace")),
                (CLIENT_ASN_HEADER.encode(), client_ip.asn_of(request.headers).encode())]
    query = scope.get("query_string") or b""
    if query:
        url = f"{url}?{query.decode('ascii', 'replace')}"
    has_body = any(name.lower() in (b"content-length", b"transfer-encoding") for name, _ in scope["headers"])
    http: httpx.AsyncClient = scope["app"].state.sponsored_forward
    try:
        answer = await http.send(
            http.build_request(scope["method"], url, headers=headers,
                               content=_body(receive) if has_body else None),
            stream=True)
    except _ClientGone:
        return
    except httpx.HTTPError as exc:
        _log.warning("event=sponsored_forward_failed endpoint_id=%s error=%s", endpoint_id, type(exc).__name__)
        return await _refuse(scope, receive, send, 503, "sponsored_unavailable",
                             policy.SPONSOR_UNAVAILABLE.message, endpoint_id)
    try:
        if call_ref := answer.headers.get("x-treg-call-id"):
            scope.setdefault("state", {})["call_ref"] = call_ref
        await send({"type": "http.response.start", "status": answer.status_code,
                    "headers": [(name.lower(), value) for name, value in answer.headers.raw
                                if name.lower() not in _NOT_RELAYED]})
        async for chunk in answer.aiter_raw():
            await send({"type": "http.response.body", "body": chunk, "more_body": True})
        await send({"type": "http.response.body", "body": b"", "more_body": False})
    finally:
        await answer.aclose()


async def _body(receive):
    while True:
        message = await receive()
        if message["type"] != "http.request":
            raise _ClientGone
        if chunk := message.get("body", b""):
            yield chunk
        if not message.get("more_body", False):
            return


async def _refuse(scope, receive, send, status: int, kind: str, message: str, endpoint_id: str) -> None:
    response = JSONResponse({"detail": {"error": kind, "endpoint_id": endpoint_id, "message": message}},
                            status_code=status, headers={"X-Treg-Error": "1", "X-Treg-Error-Code": kind})
    await response(scope, receive, send)
