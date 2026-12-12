"""Which address a request came from, decided once for every per-IP limiter, audit row and log.

`X-Forwarded-For` is a list each proxy appends to, so its FIRST entry is whatever the client
wrote: trusting it lets a script pick a fresh address per request and walk past every per-IP
limit. The address comes, in order, from:

1. `TREG_CLIENT_IP_HEADER`, a header only the edge can set (on a Cloudflare-fronted deployment
   `cf-connecting-ip`: Cloudflare refuses a request that carries its own copy);
2. the entry `TREG_TRUSTED_PROXY_HOPS` from the RIGHT of `X-Forwarded-For`, the one the nearest
   trusted proxy appended (default 1: one reverse proxy in front; 0 when clients connect directly);
3. the socket peer.
"""
from __future__ import annotations

import ipaddress
import logging
import re
import time
from collections.abc import Mapping, MutableMapping
from functools import lru_cache

from .config import get_settings

log = logging.getLogger("treg")
_MISSING_LOG_EVERY_S = 60.0
_last_missing_log = float("-inf")
_shape_reported = False
_EDGE_HEADERS = ("cf-connecting-ip", "true-client-ip", "x-real-ip", "forwarded")
_ASN = re.compile(r"[0-9]{1,10}")


def _report_shape(lower: Mapping[str, str]) -> None:
    """Once per process: which address headers the deployment's proxies deliver, names and counts
    only, never values, so an operator can tell what TREG_CLIENT_IP_HEADER can rely on."""
    global _shape_reported
    if _shape_reported:
        return
    _shape_reported = True
    present = ",".join(h for h in _EDGE_HEADERS if h in lower) or "-"
    hops = len([p for p in (lower.get("x-forwarded-for") or "").split(",") if p.strip()])
    log.info("event=client_ip_sources headers=%s forwarded_for_entries=%d", present, hops)


def _ip(value: str | None) -> str | None:
    try:
        return str(ipaddress.ip_address((value or "").strip()))
    except ValueError:
        return None


def _note_missing(header: str) -> None:
    """The configured header was absent or not an address: the edge did not set it (or a hop
    stripped it), so this request fell back. Logged at most once a minute per process."""
    global _last_missing_log
    now = time.monotonic()
    if now - _last_missing_log >= _MISSING_LOG_EVERY_S:
        _last_missing_log = now
        log.warning("event=client_ip_header_missing header=%s", header)


def from_headers(headers: Mapping[str, str], peer: str | None) -> str:
    """The client address from request headers (any casing) and the socket peer; '?' if none."""
    lower = {k.lower(): v for k, v in headers.items()}
    if lower:
        _report_shape(lower)
    s = get_settings()
    name = s.client_ip_header.strip().lower()
    if name:
        trusted = _ip(lower.get(name))
        if trusted:
            return trusted
        if "x-forwarded-for" in lower:
            # Proxied yet unmarked: the edge did not set it. A request with no X-Forwarded-For
            # never crossed a proxy (a health check, an in-process relay), so silence there.
            _note_missing(name)
    hops = s.trusted_proxy_hops
    if hops > 0:
        chain = [part.strip() for part in (lower.get("x-forwarded-for") or "").split(",") if part.strip()]
        if len(chain) >= hops:
            appended = _ip(chain[-hops])
            if appended:
                return appended
    return _ip(peer) or (peer or "?")


@lru_cache(maxsize=8)
def exempt_networks(spec: str) -> tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...]:
    """The networks a comma-separated `TREG_RATE_LIMIT_EXEMPT_IPS` names; a bare address is a
    one-host network. ValueError on anything else."""
    return tuple(ipaddress.ip_network(part.strip(), strict=False)
                 for part in spec.split(",") if part.strip())


def exempt(ip: str) -> bool:
    """True when the deployment exempts this address from per-IP rate windows."""
    nets = exempt_networks(get_settings().rate_limit_exempt_ips)
    if not nets:
        return False
    addr = _ip(ip)
    return addr is not None and any(ipaddress.ip_address(addr) in net for net in nets)


def of(request) -> str:
    """The client address of a Starlette/FastAPI request."""
    return from_headers(request.headers, request.client.host if request.client else None)


def edge_headers() -> frozenset[str]:
    """The headers only the edge sets, as configured and lowercased: `TREG_CLIENT_IP_HEADER` and
    `TREG_CLIENT_ASN_HEADER`. They describe the caller to treg and never go on to another service."""
    s = get_settings()
    return frozenset({s.client_ip_header.strip().lower(), s.client_asn_header.strip().lower()} - {""})


def asn_of(headers: Mapping[str, str]) -> str:
    """The client's autonomous system number from `TREG_CLIENT_ASN_HEADER`; "" when that is unset,
    absent or not digits."""
    name = get_settings().client_asn_header.strip().lower()
    value = next((v for k, v in headers.items() if k.lower() == name), "").strip() if name else ""
    return value if _ASN.fullmatch(value) else ""


# What the main service sets on a sponsored forward, and the sponsored service trusts only with the
# secret (routers/sponsored.py): never a caller's to send.
SPONSORED_FORWARD_HEADER = "X-Treg-Sponsored-Forward"
FORWARDED_IP_HEADER = "X-Treg-Client-Ip"
FORWARDED_ASN_HEADER = "X-Treg-Client-Asn"
FORWARD_HEADERS = (SPONSORED_FORWARD_HEADER, FORWARDED_IP_HEADER, FORWARDED_ASN_HEADER)


def forwarding_headers(ip: str, asn: str = "") -> dict[str, str]:
    """Headers that make an in-process relay (MCP -> API) resolve to `ip` and `asn` under the same
    rules."""
    headers: dict[str, str] = {}
    if _ip(ip):
        headers["X-Forwarded-For"] = ", ".join([ip] * max(1, get_settings().trusted_proxy_hops))
        name = get_settings().client_ip_header.strip()
        if name:
            headers[name] = ip
    asn_header = get_settings().client_asn_header.strip()
    if asn_header and _ASN.fullmatch(asn):
        headers[asn_header] = asn
    return headers


def pin_forwarding(headers: MutableMapping[str, str], ip: str, asn: str = "") -> None:
    """Make an in-process relay's `headers` resolve to `ip` and `asn`, or to the peer and no ASN
    when they are unknown, whatever address, ASN or sponsored-forward headers (any casing) they
    already carry."""
    names = {"x-forwarded-for", *edge_headers(), *(name.lower() for name in FORWARD_HEADERS)}
    for key in [k for k in headers if k.lower() in names]:
        headers.pop(key, None)
    headers.update(forwarding_headers(ip, asn))
