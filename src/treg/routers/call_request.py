"""The HTTP spelling of a call's options: the request headers that are treg's own, read once here
into `ClientInfo` and `CallOptions` and never relayed, and the caller's network `Origin`."""
from __future__ import annotations

from collections.abc import Iterable

from starlette.requests import Request

from .. import client_ip, hints
from ..application.call.idempotency import IDEMPOTENCY_HEADER
from ..application.call.intake import META_HEADER
from ..application.call.resolve import AUTHORIZATION_METHOD_HEADER, END_USER_HEADER
from ..application.call.service import KEEP_REPORTED_CHARGE_HEADER
from ..application.call.types import CONTROL_HEADER_PREFIX, CallOptions, ClientInfo, Origin
from ..application.hub.runner import RUN_MAX_COST_HEADER
from ..archive import MAX_AGE_HEADER
from ..client_identity import _norm_client

RawHeaders = Iterable[tuple[bytes, bytes]]
_ROUTE_PREFIX = "x-treg-route-"
_ROUTE_VARIANT = "x-treg-route"   # `call_variant.ROUTE_HEADER`: the route variant, `:pro` or `:flash` on the path


def _first(pairs: list[tuple[str, str]], name: str) -> str | None:
    wanted = name.lower()
    return next((value for key, value in pairs if key == wanted), None)


def split(raw: RawHeaders) -> tuple[tuple[tuple[bytes, bytes], ...], ClientInfo, CallOptions]:
    """`raw` without treg's own headers, and what those headers ask for."""
    relayed: list[tuple[bytes, bytes]] = []
    pairs: list[tuple[str, str]] = []
    for name, value in raw:
        name, value = bytes(name), bytes(value)
        key = name.decode("latin-1").lower()
        if name.lower().startswith(CONTROL_HEADER_PREFIX):
            pairs.append((key, value.decode("latin-1")))
        else:
            relayed.append((name, value))
            if key in (IDEMPOTENCY_HEADER, "user-agent"):
                pairs.append((key, value.decode("latin-1")))
    client = ClientInfo(
        name=_norm_client(_first(pairs, "x-treg-client") or ""),
        version=_first(pairs, "x-treg-client-version") or "",
        session=_first(pairs, "x-treg-session") or "",
        agent=_first(pairs, "x-treg-agent") or "",
        user_agent=_first(pairs, "user-agent") or "",
        hints=hints.hints_header([(k.encode("latin-1"), v.encode("latin-1")) for k, v in pairs]),
        mcp_client=_first(pairs, "x-treg-mcp-client"),
        mcp_user_agent=_first(pairs, "x-treg-mcp-user-agent"),
        mcp_caller=_first(pairs, "x-treg-mcp-caller"),
    )
    options = CallOptions(
        meta=_first(pairs, META_HEADER),
        idempotency_key=_first(pairs, IDEMPOTENCY_HEADER),
        end_user=_first(pairs, END_USER_HEADER),
        authorization_method=_first(pairs, AUTHORIZATION_METHOD_HEADER) or "",
        route=tuple((key, value) for key, value in pairs if key.startswith(_ROUTE_PREFIX) or key == _ROUTE_VARIANT),
        run_max_cost=_first(pairs, RUN_MAX_COST_HEADER),
        max_age=_first(pairs, MAX_AGE_HEADER),
        keep_reported_charge=_first(pairs, KEEP_REPORTED_CHARGE_HEADER),
    )
    return tuple(relayed), client, options


def headers_of(client: ClientInfo, options: CallOptions) -> list[tuple[bytes, bytes]]:
    """`client` and `options` spelled as the headers `split` reads, for a call that crosses another
    HTTP hop. Only what is set is spelled."""
    named = [
        ("X-Treg-Client", client.name), ("X-Treg-Client-Version", client.version),
        ("X-Treg-Session", client.session), ("X-Treg-Agent", client.agent),
        ("X-Treg-Mcp-Client", client.mcp_client),
        ("X-Treg-Mcp-User-Agent", client.mcp_user_agent), ("X-Treg-Mcp-Caller", client.mcp_caller),
        (META_HEADER, options.meta), (AUTHORIZATION_METHOD_HEADER, options.authorization_method),
        (RUN_MAX_COST_HEADER, options.run_max_cost), (MAX_AGE_HEADER, options.max_age),
        (KEEP_REPORTED_CHARGE_HEADER, options.keep_reported_charge),
    ]
    pairs = [(name, value) for name, value in named if value]
    if client.hints is not None:
        pairs.append(("X-Treg-Hints", client.hints))
    if options.end_user is not None:
        pairs.append((END_USER_HEADER, options.end_user))
    pairs.extend(options.route)
    return [(name.encode("latin-1"), value.encode("latin-1")) for name, value in pairs]


def origin(request: Request) -> Origin:
    return Origin(ip=client_ip.of(request), asn=client_ip.asn_of(request.headers))
