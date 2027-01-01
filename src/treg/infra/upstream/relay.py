"""The relay — a faithful, smart proxy. The whole product in one function.

Faithfulness contract — it alters ONLY these, everything else is relayed verbatim
(method, path, ALL query params incl. duplicates, caller headers, caller cookies, body bytes streamed):
  1. transport/hop-by-hop headers — re-derived for the new hop (forwarding stale ones corrupts
     the stream); httpx sets them correctly upstream.
  2. treg's own control/infra headers + the edge's forwarding headers (`x-treg-*`,
     `ngrok-skip-browser-warning`, `x-forwarded-*`, `x-real-ip`, `forwarded`, `via`, Cloudflare's
     `cf-connecting-ip` family and whatever `TREG_CLIENT_IP_HEADER` names) — stripped so they never
     leak upstream. A Cloudflare-fronted provider refuses any request still carrying one with 403
     error 1000 ("DNS points to prohibited IP"), and the MCP layer forwards the caller's address
     to treg's own API in that header, so every MCP call to such a provider would fail. treg's own cookies (`treg_session`, `treg_oauth_state`) are scrubbed
     from the Cookie header too (the dashboard's `credentials:'include'` Try-it would otherwise leak
     our session token to the upstream); any other caller cookies are preserved.
  3. the credential(s) the tool's bindings inject — overwrite only their target header, query
     parameter or top-level JSON field, or fill their own `{name}` path segment. A JSON binding
     buffers, parses and reserializes the object; it is semantic JSON relay, not byte-faithful, and
     is forbidden for raw-body-signature APIs.
  4. on treg's SHARED key only (tier 4), the caller's `Idempotency-Key` is re-scoped per org by
     `scope_shared_idempotency_key` before the request is built. Every org shares one provider
     account there, so a provider that honors the header would hand org B the job org A created
     under the same label — and the ownership record would then make B its owner (reproduced live
     against LeadsForge, 2026-09-09). The caller loses nothing: treg's own idempotency table already
     replays their answer for the same label. A team's own key relays the header verbatim.
  5. on treg's SHARED key only, the caller's `User-Agent` is replaced by treg's own
     (`TREG_USER_AGENT`, by `identify_as_treg`). The provider sees treg's account there, and a
     library default such as Python's is read as bot traffic: Cloudflare rules answered 403 (error
     1010) to every `Python-urllib` call on LimaData, and to Wiza's phone reveals for a day, both on
     treg's key. A team's own key relays the caller's header verbatim.
  6. on treg's SHARED key only, when the provider's catalog file names a `client_header` and
     `TREG_CLIENT_ID_SECRET` is set, that header carries treg's opaque code for the calling team
     (`tag_shared_client`): HMAC-SHA256 of the secret over (provider, team), so the provider can
     split usage, errors and cost per customer on treg's one account without learning who the
     customer is, and two providers' codes for one team do not match. Any value the caller sent
     under that name is replaced. A team's own key relays the caller's headers verbatim, save
     rule 7.
  7. `Accept-Encoding` defaults to `identity` when absent. The application forces `identity`
     for bodies it needs to parse or archive. Any other call carrying an injected credential, a
     team's own tool included, and any call checked for people opt-outs keeps only the encodings
     the application can decode (`readable_encodings_only`): the provider compresses its error
     with what the caller offered, and an error the credential scan cannot read is replaced
     whole. Every other request carries the caller's value as sent.
  8. on treg's SHARED key only, when the provider's catalog file names a `partner_header` and the
     deployment holds a partner name for the account the call uses (`TREG_PLATFORM_PARTNERS`),
     that header carries the name (`tag_partner`): the provider attributes the account's traffic to
     the deployment. The name is the deployment's, never the catalog's, so another deployment of
     this code sends none. Any value the caller sent under that name is replaced. A team's own key
     relays the caller's headers verbatim.

Except for that explicit JSON-binding contract, it never buffers the body (rule 5: stream, don't
duplicate) and uses the shared long-lived httpx client (rule 1: keepalive). Secrets are passed
already-loaded (api does the DB work).
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import inspect
import json
from collections.abc import Awaitable, Callable
from contextvars import ContextVar

import httpx

from ... import client_ip, jsontext, oauth_providers
from .. import credential_cipher
from ...application.call.types import GatewayFailed, UpstreamRequest, UpstreamResponse
from ...config import TREG_USER_AGENT, get_settings
from ...models import Secret, Tool
from . import injectors, pathsegment
from .ssrf import AddressLookupTimedOut, callable_url

# Connection-level headers that belong to a single hop and must NOT be forwarded as-is.
_HOP_BY_HOP = frozenset(
    {
        "host", "content-length", "connection", "keep-alive", "proxy-authenticate",
        "proxy-authorization", "te", "trailers", "transfer-encoding", "upgrade",
    }
)
# The edge's forwarding headers + third-party infra — never leak to the upstream. treg's OWN headers
# are handled by the `x-treg-` PREFIX rule below, not by name, so the next one added is covered too.
_CONTROL = frozenset(
    {
        "ngrok-skip-browser-warning",
        "x-forwarded-for", "x-forwarded-proto", "x-forwarded-host", "x-forwarded-port",
        "x-real-ip", "forwarded", "via",
        # The headers Cloudflare's edge adds on the way in (and the MCP layer re-sends in process).
        "cf-connecting-ip", "cf-connecting-ipv6", "cf-pseudo-ipv4", "true-client-ip",
        "cf-ipcountry", "cf-ray", "cf-visitor", "cf-worker", "cf-ew-via", "cdn-loop",
    }
)
_TREG_PREFIX = "x-treg-"
_DROP_REQUEST = _HOP_BY_HOP | _CONTROL


def _is_dropped_request_header(name: str, extra: frozenset[str], edge: frozenset[str]) -> bool:
    """Whether a caller header is ours/hop-by-hop, or one of the `edge` headers this deployment
    reads the caller's address and ASN from, and must not reach the upstream."""
    return name in _DROP_REQUEST or name in extra or name.startswith(_TREG_PREFIX) or name in edge


_IDEMPOTENCY_HEADER = b"idempotency-key"


def _unique_json_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    """Build an object while refusing ambiguous duplicate keys before credential injection."""
    result: dict[str, object] = {}
    for name, value in pairs:
        if name in result:
            raise ValueError(f"duplicate JSON object key: {name}")
        result[name] = value
    return result


def identify_as_treg(raw_headers: tuple[tuple[bytes, bytes], ...]) -> tuple[tuple[bytes, bytes], ...]:
    """Rewrite 5 of the faithfulness contract: on treg's shared key the caller's User-Agent becomes
    treg's own (see the module docstring for the providers that blocked library defaults)."""
    kept = tuple((k, v) for k, v in raw_headers if k.lower() != b"user-agent")
    return kept + ((b"user-agent", TREG_USER_AGENT.encode()),)


def readable_encodings_only(
    raw_headers: tuple[tuple[bytes, bytes], ...], codings: frozenset[str],
) -> tuple[tuple[bytes, bytes], ...]:
    """Rewrite 7 of the faithfulness contract: the caller's `Accept-Encoding` keeping only `codings`
    and `identity` (`identity` when none is left), for a request whose answer the call application
    reads whole to search: a coding it cannot decode would hide what it must search. No header is
    left as none: the relay then asks for identity."""
    values = [v.decode("latin-1") for k, v in raw_headers if k.lower() == b"accept-encoding"]
    if not values:
        return raw_headers
    allowed = codings | {"identity"}
    kept = [part.strip() for value in values for part in value.split(",")
            if part.strip() and part.split(";", 1)[0].strip().lower() in allowed]
    rest = tuple((k, v) for k, v in raw_headers if k.lower() != b"accept-encoding")
    return rest + ((b"accept-encoding", (", ".join(kept) or "identity").encode("latin-1")),)


def shared_client_code(secret: str, provider: str, org_id: int) -> str:
    """treg's opaque code for one team at one provider: stable per (provider, team), not reversible
    without the secret, and different at every provider."""
    mac = hmac.new(secret.encode(), f"{provider}\x1f{org_id}".encode(), hashlib.sha256)
    return "t_" + mac.hexdigest()[:24]


def tag_shared_client(
    raw_headers: tuple[tuple[bytes, bytes], ...], header: str | None, provider: str, org_id: int,
) -> tuple[tuple[bytes, bytes], ...]:
    """Rewrite 6 of the faithfulness contract: on treg's shared key, the provider's declared client
    header carries treg's code for the team. Nothing changes when the provider declares no header
    or the secret is unset."""
    secret = get_settings().client_id_secret
    if not header or not secret:
        return raw_headers
    name = header.lower().encode()
    kept = tuple((k, v) for k, v in raw_headers if k.lower() != name)
    return kept + ((name, shared_client_code(secret, provider, org_id).encode()),)


def tag_partner(
    raw_headers: tuple[tuple[bytes, bytes], ...], header: str | None, provider: str, tool: Tool,
) -> tuple[tuple[bytes, bytes], ...]:
    """Rewrite 8 of the faithfulness contract: on treg's shared key, the provider's declared partner
    header carries the deployment's partner name for the account `tool` injects. Nothing changes
    when the provider declares no header or that account holds no name."""
    if not header:
        return raw_headers
    account = next((b.get("account") for b in tool.bindings if b.get("platform_setting")), None)
    value = get_settings().platform_partner(provider, account)
    if not value:
        return raw_headers
    name = header.lower().encode()
    kept = tuple((k, v) for k, v in raw_headers if k.lower() != name)
    return kept + ((name, value.encode()),)


def scope_shared_idempotency_key(
    raw_headers: tuple[tuple[bytes, bytes], ...], org_id: int,
    *, pinned_tags: dict | None = None,
) -> tuple[tuple[bytes, bytes], ...]:
    """Rewrite 4 of the faithfulness contract: partition the caller's idempotency label by org and enforced pin.

    Only for calls on treg's shared provider key. The value is an opaque, fixed-length digest of
    (org, pin, label): distinct pins do not share a provider dedupe entry. With no pin, the
    existing (org, label) digest is preserved. The same scope retrying the
    same label still hits the provider's own dedupe should treg's replay window miss it.
    """
    scope = f"{org_id}\x1f".encode()
    if pinned_tags:
        scope += b"pins:" + json.dumps(pinned_tags, sort_keys=True, separators=(",", ":")).encode() + b"\x1f"
    return tuple(
        (k, hashlib.sha256(scope + v).hexdigest().encode())
        if k.lower() == _IDEMPOTENCY_HEADER else (k, v)
        for k, v in raw_headers
    )
_DROP_RESPONSE = _HOP_BY_HOP
_TREG_COOKIES = frozenset({"treg_session", "treg_oauth_state"})  # an upstream may not set these


def _drop_browser_cookies(headers: httpx.Headers) -> None:
    """A browser's Cookie header is its jar for treg's own site: the session, analytics and
    support-chat ids, none of it the upstream's. Drop it whole when the request came from a browser
    (fetch metadata, or a `treg_` cookie in the jar). A Cookie an agent writes is relayed as sent."""
    jar = headers.get_list("cookie")
    if not jar:
        return
    names = {pair.split("=", 1)[0].strip().lower() for value in jar for pair in value.split(";")}
    if "sec-fetch-site" in headers or "sec-fetch-mode" in headers or any(n.startswith("treg_") for n in names):
        del headers["cookie"]



# Set by a caller that needs to know the request actually left: called once every local check
# above has passed, immediately before the send. Not called for a request refused here.
ON_SEND: ContextVar[Callable[[], None] | None] = ContextVar("relay_on_send", default=None)
# Set by a caller that needs to know the request was actually written: called when the transport
# starts writing the request headers (httpcore's `send_request_headers` trace), so not for a
# request still waiting for a connection or one whose connection could not be opened.
ON_WRITE: ContextVar[Callable[[], None] | None] = ContextVar("relay_on_write", default=None)

_HEADER_WRITE_EVENTS = frozenset({"http11.send_request_headers.started",
                                  "http2.send_request_headers.started"})


def _trace_header_write(upstream_req: httpx.Request, on_write: Callable[[], None]) -> None:
    prior = upstream_req.extensions.get("trace")

    async def trace(event: str, info: dict) -> None:
        if event in _HEADER_WRITE_EVENTS:
            on_write()
        if prior is not None:
            result = prior(event, info)
            if inspect.isawaitable(result):
                await result

    upstream_req.extensions["trace"] = trace

async def relay(
    request: UpstreamRequest,
    upstream_url: str,
    tool: Tool,
    secrets: dict[int, Secret],
    client: httpx.AsyncClient,
    drop_params: set[str] | None = None,
    force_identity: bool = False,
    before_outbound: Callable[[], Awaitable[None]] | None = None,
) -> UpstreamResponse:
    # Headers: preserve everything (incl. duplicates / cookies) except hop-by-hop + our token.
    # `.raw` is the original (bytes, bytes) pairs; httpx.Headers is a multidict, so binding
    # injection (headers[name]=v) overwrites only its target and leaves the rest untouched.
    # RFC 7230 §6.1: also drop any header NAMED in the caller's own Connection header.
    req_drop = _connection_named(_header_value(request.raw_headers, "connection"))
    edge = client_ip.edge_headers()
    headers = httpx.Headers(
        [(k, v) for k, v in request.raw_headers
         if not _is_dropped_request_header(k.decode("latin-1").lower(), req_drop, edge)]
    )
    _drop_browser_cookies(headers)
    # The body is relayed RAW (aiter_raw), and httpx adds its own `Accept-Encoding: gzip,...` when
    # the request has none: ask for identity so a caller never gets gzip it did not ask for.
    if "accept-encoding" not in headers:
        headers["accept-encoding"] = "identity"
    # Metered marketplace calls OVERRIDE the caller's choice: the settle path must json-parse the
    # buffered body for the provider's own reported charge, and a caller-requested gzip would hand
    # it compressed bytes, and the charge would silently fall back to the estimate.
    if force_identity:
        headers["accept-encoding"] = "identity"
    # Query: a list of pairs preserves duplicate keys verbatim (?tag=a&tag=b). A marketplace
    # endpoint-id call may have CONSUMED some params into the path (`{siteUrl}` placeholders) —
    # those must not also reach the upstream as query noise. The call application may already
    # have appended a catalog ceiling_param the caller did not send; it is forwarded like any
    # other query param.
    params: list[tuple[str, str]] = [
        (k, v) for k, v in request.query_items
        if not drop_params or k not in drop_params
    ]

    json_bindings = any(binding.get("location") == "json" for binding in tool.bindings)
    json_body: dict[str, object] | None = None
    if json_bindings:
        if not request.has_body or request.body_read is None:
            raise GatewayFailed(
                "injection_failed", status_code=502,
                detail="JSON credential injection requires a readable request body")
        try:
            parsed = json.loads(await request.body_read(), object_pairs_hook=_unique_json_object)
        except ValueError as exc:
            raise GatewayFailed(
                "injection_failed", status_code=502,
                detail="JSON credential injection requires valid JSON with unique object keys") from exc
        if not isinstance(parsed, dict):
            raise GatewayFailed(
                "injection_failed", status_code=502,
                detail="JSON credential injection requires a JSON object request body")
        json_body = parsed

    # Apply every binding (a request may need several credentials at once).
    path_values: dict[str, str] = {}
    for binding in tool.bindings:
        # A PLATFORM binding injects one of treg's own credentials (Google Ads' developer token),
        # read from settings rather than an org secret. Keeping it out of the org's secret store
        # matters: it's treg's credential, not the tenant's, so it must not be readable by them or
        # extractable through a local run.
        setting = binding.get("platform_setting")
        if setting:
            team_account = binding.get("team_account")
            if team_account:
                # treg's key on a provider with team accounts: the calling team's own sub-account,
                # never the main key, which would act on treg's main account for every team.
                value = credential_cipher.team_key(str(team_account))
                if not value:
                    raise GatewayFailed(
                        "injection_failed", status_code=502,
                        detail=f"this call holds no {team_account} team account key")
            else:
                value = get_settings().platform_credential(setting, binding.get("account"))
            if not value:
                raise GatewayFailed(
                    "injection_failed", status_code=502,
                    detail=f"this server has no {setting} configured")
            try:
                injectors.inject(headers, params, binding, value, json_body=json_body,
                                 path_values=path_values)
            except ValueError as exc:
                raise GatewayFailed(
                    "injection_failed", status_code=502,
                    detail=f"credential injection failed: {exc}") from exc
            continue
        secret = secrets[binding["secret_id"]]
        raw = credential_cipher.opened(secret)
        try:
            injectors.inject(headers, params, binding, raw, json_body=json_body,
                             path_values=path_values)
        except ValueError as exc:
            raise GatewayFailed(
                "injection_failed", status_code=502,
                detail=f"credential injection failed: {exc}") from exc
        # Part of the injected credential on treg's Meta app: the HMAC pairing its token with the app.
        if proof := oauth_providers.connection_appsecret_proof(secret, binding, raw, upstream_url):
            params[:] = [(k, v) for (k, v) in params if k != "appsecret_proof"]
            params.append(("appsecret_proof", proof))

    # A path binding fills only its own `{name}` segment of the upstream path.
    try:
        upstream_url = pathsegment.fill(upstream_url, path_values)
    except ValueError as exc:
        raise GatewayFailed(
            "injection_failed", status_code=502,
            detail=f"credential injection failed: {exc}") from exc

    # Only carry a body when the caller actually sent one — otherwise passing an (unsized) stream
    # makes httpx frame the request `Transfer-Encoding: chunked`, putting a bogus body-frame on a
    # GET/HEAD/OPTIONS (which strict upstreams reject).
    content = (jsontext.dumps_bytes(json_body, separators=(",", ":"))
               if json_body is not None else request.body_stream() if request.has_body else None)
    # A streamed body with no length makes httpx frame it `Transfer-Encoding: chunked`. The bytes are
    # the caller's, unaltered, so the caller's own Content-Length is exact — carry it, and httpx
    # frames the upstream request with it instead. Meta's Graph API edge does not read a chunked
    # request body: every JSON/form/multipart POST arrived as a bodyless request, and an ad creative
    # sent that way failed "Ad incomplete". A caller who streamed chunked stays chunked.
    if json_body is not None:
        headers["content-length"] = str(len(content))
    elif content is not None and (cl := _header_value(request.raw_headers, "content-length")):
        headers["content-length"] = cl
    # Merge the query onto the URL rather than passing params=: httpx REPLACES a URL's existing
    # query whenever params is given (even an empty list), which silently stripped a catalog path's
    # own query — LinkedIn's `/rest/images?action=initializeUpload`, Facebook's `?is_hidden=true`.
    # Same trap, same fix as the health probe (health.py).
    try:
        url = callable_url(upstream_url, params)
    except httpx.InvalidURL as exc:
        raise GatewayFailed(
            "invalid_url", status_code=400, detail=f"the upstream URL is not valid: {exc}") from None
    upstream_req = client.build_request(request.method, url, headers=headers, content=content)
    # Call-time SSRF guard: resolve the upstream host NOW and refuse an internal target — defeats DNS
    # rebinding (base_url was public at registration, its DNS now points at 169.254.169.254 / localhost).
    from . import health
    if get_settings().proxy_ssrf_check:
        try:
            public = await health.host_is_public_async(upstream_req.url.host, health.host_is_public)
        except AddressLookupTimedOut:
            raise GatewayFailed(
                "ssrf_refused", status_code=502,
                detail="upstream host address lookup timed out") from None
        if not public:
            raise GatewayFailed(
                "ssrf_refused", status_code=502,
                detail="upstream host resolves to a non-public address")
    if before_outbound is not None:
        await before_outbound()
    if (on_send := ON_SEND.get()) is not None:
        on_send()
    if (on_write := ON_WRITE.get()) is not None:
        _trace_header_write(upstream_req, on_write)
    upstream_resp = await client.send(upstream_req, stream=True)

    # Response drop set: hop-by-hop + whatever the upstream marked hop-by-hop via its Connection
    # header. Keep upstream Content-Length on a bodyless reply (HEAD/204/304) — that's the whole
    # point of HEAD; for a normal GET we re-frame so it's dropped.
    drop_resp = _DROP_RESPONSE | _connection_named(upstream_resp.headers.get("connection"))
    if request.method == "HEAD" or upstream_resp.status_code in (204, 304):
        drop_resp = drop_resp - {"content-length"}
    # Relay every remaining upstream header verbatim (incl. multiple Set-Cookie), EXCEPT a
    # Set-Cookie for one of treg's own cookies — a registered upstream must not be able to
    # overwrite the operator's treg_session / treg_oauth_state under treg's origin (fixation).
    raw_headers = [
        (k.lower(), v)
        for k, v in upstream_resp.headers.raw
        if k.decode("latin-1").lower() not in drop_resp
        and not _is_treg_setcookie(k.decode("latin-1"), v.decode("latin-1"))
    ]
    # A browser navigating to /call/... must not render upstream HTML as an active document under
    # treg's origin (reflected XSS with the session cookie). Agents ignore both headers.
    raw_headers.append((b"x-content-type-options", b"nosniff"))
    raw_headers.append((b"content-security-policy", b"sandbox"))
    return UpstreamResponse(
        status=upstream_resp.status_code,
        raw_headers=tuple(raw_headers),
        body_stream=upstream_resp.aiter_raw(),
        close=_close_once(upstream_resp.aclose),
    )


def _close_once(close: Callable[[], Awaitable[None]]) -> Callable[[], Awaitable[None]]:
    """Join one close task even when its caller is cancelled or invokes cleanup repeatedly."""
    task: asyncio.Task[None] | None = None

    async def close_once() -> None:
        nonlocal task
        if task is None:
            task = asyncio.create_task(close())
        interrupted = False
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                interrupted = True
        await task
        if interrupted:
            raise asyncio.CancelledError

    return close_once


def _connection_named(conn: str | None) -> frozenset[str]:
    """The header names a peer marked connection-scoped via its `Connection` header (RFC 7230)."""
    if not conn:
        return frozenset()
    return frozenset(t.strip().lower() for t in conn.split(",") if t.strip())


def _header_value(raw_headers: tuple[tuple[bytes, bytes], ...], name: str) -> str | None:
    wanted = name.encode("latin-1")
    for key, value in reversed(raw_headers):
        if key.lower() == wanted:
            return value.decode("latin-1")
    return None


def _is_treg_setcookie(name: str, value: str) -> bool:
    return name.lower() == "set-cookie" and value.split("=", 1)[0].strip().lower() in _TREG_COOKIES
