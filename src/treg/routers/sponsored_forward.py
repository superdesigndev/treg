"""The main service's half of a sponsored call: `/call/<endpoint_id>:free` goes to the sponsored
service before any authentication, team or money read here, and its answer comes back as sent
(docs/context/architecture/policy-extensions.md, "Forwarding")."""
from __future__ import annotations

import hmac
import logging
from urllib.parse import quote, unquote

import httpx
from fastapi.responses import JSONResponse
from starlette.requests import Request

from .. import call_variant, client_ip, policy
from ..application import daily_free
from ..application.call import call_errors, sponsored as sponsored_call
from ..application.call.types import Origin
from ..config import get_settings
from .sponsored import CLIENT_ASN_HEADER, CLIENT_IP_HEADER, FORWARD_HEADER, MISCONFIGURED

PREFIX = "/call/"
_PREFIX_BYTES = PREFIX.encode()
# Past the sponsored call's own deadline: its caller read, the grant's finish and the transfer.
_ANSWER_MARGIN_S = 10.0
_CONNECT_S = 3.0
_POOL_S = 2.0
RETRY_AFTER_S = 5
# The request never reached the sponsored service, so nothing ran.
_NOT_SENT = (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)
INTERRUPTED = ("The sponsored service stopped answering after the call reached it, so the call may still "
               f"have run. Try again in {RETRY_AFTER_S} s.")
MISCONFIGURED_FORWARD = ("Sponsored calls are unavailable: this deployment's forward to its sponsored service is "
                         "misconfigured. Call the endpoint without :free to pay its normal price.")
FORWARDED_HERE = ("A main service does not serve forwarded calls: TREG_SPONSORED_FORWARD_URL points at a main "
                  "service instead of the sponsored service.")
UNRECOGNIZED = (f"This path spells its {PREFIX} prefix with an encoded character, and a call variant is "
                f"read only after a literal {PREFIX}. Write the prefix as {PREFIX}.")
_HOP_BY_HOP = frozenset({b"connection", b"keep-alive", b"proxy-connection", b"proxy-authenticate",
                         b"proxy-authorization", b"te", b"trailer", b"transfer-encoding", b"upgrade"})
_NOT_SENT_ON = _HOP_BY_HOP | {b"host", FORWARD_HEADER.lower().encode(),
                              CLIENT_IP_HEADER.lower().encode(), CLIENT_ASN_HEADER.lower().encode()}
# The ASGI server adds its own.
_NOT_RELAYED = _HOP_BY_HOP | {b"date", b"server", call_variant.SPONSORED_OUTCOME.encode()}
_FORWARD_NAME = FORWARD_HEADER.lower().encode()
_PRINTABLE = bytes(range(0x21, 0x7F)).decode()
_log = logging.getLogger("treg")


class _ClientGone(Exception):
    pass


def client() -> httpx.AsyncClient:
    """The one client every forward of this process shares."""
    s = get_settings()
    return httpx.AsyncClient(
        trust_env=False,
        timeout=httpx.Timeout(sponsored_call.deadline_s() + _ANSWER_MARGIN_S, connect=_CONNECT_S, pool=_POOL_S),
        limits=httpx.Limits(max_keepalive_connections=s.upstream_max_keepalive_connections,
                            max_connections=s.upstream_max_connections),
    )


class Refused(Exception):
    """The main service's own answer to a call variant it does not forward."""

    def __init__(self, status: int, kind: str, message: str, endpoint_id: str, *,
                 retry_after_s: int | None = None) -> None:
        super().__init__(kind)
        self.status = status
        self.kind = kind
        self.message = message
        self.endpoint_id = endpoint_id
        self.retry_after_s = retry_after_s

    def body(self) -> dict:
        return {"detail": {"error": self.kind, "endpoint_id": self.endpoint_id, "message": self.message}}

    def headers(self) -> dict[str, str]:
        headers = {"X-Treg-Error": "1", "X-Treg-Error-Code": self.kind}
        if self.retry_after_s is not None:
            headers["Retry-After"] = str(self.retry_after_s)
        return headers


async def forward(app, method: str, endpoint_id: str, query: bytes,
                  headers: list[tuple[bytes, bytes]], body, origin: Origin) -> httpx.Response:
    """Forward one sponsored call on `app`'s forward client and return its answer, streaming: the
    caller closes it. `headers`
    are the request's own, and `origin` the client's address and ASN as this service saw them.
    Raises `Refused` when this deployment forwards no sponsored call, or the forward failed or was
    refused as a forward."""
    if not daily_free.forwards():
        raise Refused(400, "sponsored_not_offered", policy.SPONSOR_NOT_OFFERED.message, endpoint_id)
    edge = {name.encode("latin-1") for name in client_ip.edge_headers()}
    sent = [(name, value) for name, value in headers if name.lower() not in _NOT_SENT_ON and name.lower() not in edge]
    sent += [(FORWARD_HEADER.encode(), get_settings().sponsored_forward_token.encode()),
             (CLIENT_IP_HEADER.encode(), origin.ip.encode("ascii", "replace")),
             (CLIENT_ASN_HEADER.encode(), origin.asn.encode())]
    url = f"{get_settings().sponsored_forward_url.rstrip('/')}{PREFIX}{endpoint_id}"
    if query:
        url = f"{url}?{_ascii(query)}"
    try:
        http: httpx.AsyncClient = app.state.sponsored_forward
        answer = await http.send(http.build_request(method, url, headers=sent, content=body), stream=True)
    except _ClientGone:
        raise
    except httpx.HTTPError as exc:
        _log.warning("event=sponsored_forward_failed endpoint_id=%s error=%s", endpoint_id, type(exc).__name__)
        # Paying for the call instead is offered only when nothing ran; once sent, the sponsored
        # call may still be running and counted, and paying for it too would pay twice.
        if isinstance(exc, _NOT_SENT):
            raise Refused(503, "sponsored_unavailable", policy.SPONSOR_UNAVAILABLE.message, endpoint_id,
                          retry_after_s=RETRY_AFTER_S) from exc
        raise Refused(503, "sponsored_interrupted", INTERRUPTED, endpoint_id,
                      retry_after_s=RETRY_AFTER_S) from exc
    if answer.headers.get("x-treg-error-code") == MISCONFIGURED:
        # The far end refused the forward itself (a wrong secret, or a URL that points at a main
        # service): nothing ran, and its own answer would read as the caller's fault.
        await answer.aclose()
        _log.warning("event=sponsored_forward_misconfigured endpoint_id=%s status=%d", endpoint_id, answer.status_code)
        raise Refused(503, MISCONFIGURED, MISCONFIGURED_FORWARD, endpoint_id)
    if answer.status_code >= 500 and not answer.headers.get("x-treg-call-id"):
        # Every answer of a call carries its call id; a server error without one is the server's
        # own (a call its shutdown cancelled, a crash), sent once the call may have run.
        await answer.aclose()
        _log.warning("event=sponsored_forward_failed endpoint_id=%s error=ServerError%d", endpoint_id, answer.status_code)
        raise Refused(503, "sponsored_interrupted", INTERRUPTED, endpoint_id, retry_after_s=RETRY_AFTER_S)
    return answer


class SponsoredForwardMiddleware:
    """Pure ASGI, ahead of the `/call/` route: a request whose path names no call variant passes
    through untouched."""

    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or not scope["path"].startswith(PREFIX):
            return await self.app(scope, receive, send)
        if _forwarded(scope):
            _log.warning("event=sponsored_forward_misconfigured reason=forwarded_to_main")
            return await _refuse(scope, receive, send, Refused(403, MISCONFIGURED, FORWARDED_HERE,
                                                               scope["path"][len(PREFIX):]))
        raw_path = scope.get("raw_path") or scope["path"].encode()
        if not raw_path.startswith(_PREFIX_BYTES):
            # `/%63all/x:free` or `/call%2Fx:free`: routed as `/call/`, but a variant written after
            # a prefix spelled that way is not read here, so it would reach the paid route.
            if call_variant.could_name_one(_ascii(raw_path)):
                return await _refuse(scope, receive, send, Refused(400, "unrecognized_call_path", UNRECOGNIZED,
                                                                   scope["path"][len(PREFIX):]))
            return await self.app(scope, receive, send)
        raw_rest = raw_path[len(_PREFIX_BYTES):]
        if b":" not in raw_rest and b"%3" not in raw_rest:
            return await self.app(scope, receive, send)
        rest = _ascii(raw_rest)
        try:
            endpoint_id, variant = call_variant.split(rest)
        except call_variant.UnknownVariant:
            return await _refuse(scope, receive, send,
                                 Refused(400, "unknown_call_variant", call_variant.unknown(rest), rest))
        if variant is None:
            return await self.app(scope, receive, send)
        if daily_free.as_route(unquote(endpoint_id), variant):
            return await self._route(scope, receive, send, endpoint_id, variant, rest)
        await _forward(scope, receive, send, endpoint_id)

    async def _route(self, scope, receive, send, endpoint_id: str, variant: str, rest: str):
        """A variant that stays on the paid path: the endpoint id alone, and `X-Treg-Route`."""
        name = call_variant.ROUTE_HEADER.encode()
        sent = [value.decode("latin-1") for key, value in scope["headers"] if key.lower() == name]
        if conflict := next((c for v in sent if (c := call_variant.route_conflict(v, variant))), None):
            return await _refuse(scope, receive, send, Refused(400, "route_variant_conflict", conflict, rest))
        headers = [(k, v) for k, v in scope["headers"] if k.lower() != name] + [(name, variant.encode())]
        return await self.app({**scope, "path": PREFIX + unquote(endpoint_id),
                               "raw_path": _PREFIX_BYTES + endpoint_id.encode(), "headers": headers},
                              receive, send)


async def _forward(scope, receive, send, endpoint_id: str) -> None:
    request = Request(scope)
    has_body = any(name.lower() in (b"content-length", b"transfer-encoding") for name, _ in scope["headers"])
    try:
        answer = await forward(
            scope["app"], scope["method"], endpoint_id, scope.get("query_string") or b"",
            list(scope["headers"]), _body(receive) if has_body else None,
            Origin(ip=client_ip.of(request), asn=client_ip.asn_of(request.headers)))
    except _ClientGone:
        return
    except Refused as refused:
        return await _refuse(scope, receive, send, refused)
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


def _forwarded(scope) -> bool:
    """Whether the request carries this deployment's forward secret, which only a main service sends."""
    expected = get_settings().sponsored_forward_token.encode()
    return bool(expected) and any(name.lower() == _FORWARD_NAME and hmac.compare_digest(value, expected)
                                  for name, value in scope["headers"])


def _ascii(raw: bytes) -> str:
    """`raw` with each octet outside printable ASCII percent-encoded: the same octets, in a form
    the forward's URL can carry."""
    return quote(raw, safe=_PRINTABLE)


async def _body(receive):
    while True:
        message = await receive()
        if message["type"] != "http.request":
            raise _ClientGone
        if chunk := message.get("body", b""):
            yield chunk
        if not message.get("more_body", False):
            return


async def _refuse(scope, receive, send, refused: Refused) -> None:
    if not _forwarded(scope):
        call_errors.emit(refused.status, org_id=None, call_ref=None, road="catalog",
                         endpoint_id=refused.endpoint_id, kind=refused.kind, answered=False)
    response = JSONResponse(refused.body(), status_code=refused.status, headers=refused.headers())
    await response(scope, receive, send)
