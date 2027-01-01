"""Framework-neutral SSRF guards for upstream and webhook targets."""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import socket
from collections.abc import Iterable
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from urllib.parse import urlsplit

import anyio
import httpcore
import httpx

_log = logging.getLogger(__name__)


def _is_public_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    # is_global also accepts multicast and the NAT64 translation prefix 64:ff9b::/96,
    # including mappings to non-global IPv4 addresses. is_reserved blocks that prefix.
    return ip.is_global and not ip.is_multicast and not ip.is_reserved


def callable_url(url: str, params: Iterable[tuple[str, str]] = ()) -> httpx.URL:
    """`url` with `params` added, as the HTTP client will use it, or `httpx.InvalidURL`. httpx decodes
    the host and opens the port only when it sends, so a bad one is found here instead."""
    try:
        parsed = httpx.URL(url)
        for k, v in params:
            parsed = parsed.copy_add_param(k, v)
        parsed.host  # noqa: B018 - decoding it is the check
    except UnicodeError as exc:
        raise httpx.InvalidURL(f"Invalid hostname or character: {exc}") from None
    if parsed.port is not None and not 0 <= parsed.port <= 65535:
        raise httpx.InvalidURL("Invalid port: outside 0-65535")
    return parsed


def safe_webhook_url(url: str | None, *, fold_trailing_dot: bool = True) -> bool:
    """Allow only globally routable unicast addresses for HTTP(S) webhook targets.

    DNS names are checked at call time; local names and non-public literals are refused here
    so webhooks cannot target metadata endpoints or internal services through blind SSRF.
    """
    if not url:
        return False
    try:
        u = urlsplit(url)
    except ValueError:
        return False
    if u.scheme not in ("http", "https") or not u.hostname:
        return False
    try:
        callable_url(url)  # the client that will call it reads some hosts more strictly than urlsplit
    except httpx.InvalidURL:
        return False
    host = u.hostname.lower()
    if fold_trailing_dot:
        host = host.rstrip(".")
    if host == "localhost" or host.endswith(".local") or host.endswith(".internal"):
        return False
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        # Not a standard literal — but decimal/hex/octal/short forms (2130706433, 0x7f000001, 127.1) still
        # resolve to an IP and would reach loopback/internal. Normalize via inet_aton and re-check; a real
        # DNS name fails inet_aton and gets the best-effort allow (call-time resolution catches rebinding).
        try:
            ip = ipaddress.ip_address(socket.inet_aton(host))
        except (OSError, ValueError):
            return True  # a genuine DNS name
    return _is_public_ip(ip)


def public_addresses(host: str) -> tuple[str, ...]:
    """RESOLVE `host`: every address it names when all of them are public, otherwise none. An
    unresolvable host has none, so it is refused rather than left for the HTTP client to try."""
    if not host:
        return ()
    try:
        infos = socket.getaddrinfo(host, None)
    except OSError:
        return ()
    addresses: list[str] = []
    for info in infos:
        try:
            ip = ipaddress.ip_address(info[4][0])
        except ValueError:
            return ()
        if not _is_public_ip(ip):
            return ()
        if str(ip) not in addresses:
            addresses.append(str(ip))
    return tuple(addresses)


def host_is_public(host: str) -> bool:
    """Call-time SSRF guard: a name that passed the registration check but now points at an
    internal IP is refused. The connection itself is pinned by `pinned_transport`."""
    return bool(public_addresses(host))


class AddressLookupTimedOut(TimeoutError):
    """The address could not be confirmed in time. The request is still refused, but this says
    nothing about the host or a credential behind it."""


_executor: ThreadPoolExecutor | None = None


@dataclass(eq=False)
class _Lookup:
    job: Future
    answer: asyncio.Future
    waiters: int = 0


_inflight: dict[object, _Lookup] = {}


def _lookup_executor() -> ThreadPoolExecutor:
    global _executor
    if _executor is None:
        from ...config import get_settings
        _executor = ThreadPoolExecutor(
            max_workers=max(1, get_settings().ssrf_lookup_threads), thread_name_prefix="treg-ssrf-dns")
    return _executor


async def host_is_public_async(host: str, check=None) -> bool:
    """host_is_public off the event loop, on a small dedicated pool. At most one lookup per host is in
    flight; a caller arriving meanwhile awaits the same answer. No verdict is kept once it lands. A
    caller that has waited `ssrf_lookup_timeout_s` gets AddressLookupTimedOut. A lookup still queued when its last
    caller stops waiting is dropped; one already running cannot be interrupted and finishes on its
    thread."""
    if not host:
        return False
    return await _shared_lookup(host, host, check or host_is_public)


async def public_addresses_async(host: str) -> tuple[str, ...]:
    """public_addresses off the event loop, sharing host_is_public_async's pool, timeout and
    one-lookup-per-host rule."""
    if not host:
        return ()
    return await _shared_lookup(("addresses", host), host, public_addresses)


async def _shared_lookup(key, host: str, resolve):
    lookup = _inflight.get(key)
    if lookup is None:
        job = _lookup_executor().submit(resolve, host)
        lookup = _Lookup(job, asyncio.wrap_future(job))
        _inflight[key] = lookup
        lookup.answer.add_done_callback(_forget(key, lookup))
    from ...config import get_settings
    lookup.waiters += 1
    try:
        return await asyncio.wait_for(asyncio.shield(lookup.answer), get_settings().ssrf_lookup_timeout_s)
    except TimeoutError:
        _log.warning("ssrf_lookup_timeout")
        raise AddressLookupTimedOut("address lookup timed out") from None
    finally:
        lookup.waiters -= 1
        if not lookup.waiters and lookup.job.cancel() and _inflight.get(key) is lookup:
            del _inflight[key]  # Future.cancel() succeeds only for a lookup that has not started


def _forget(key, lookup: _Lookup):
    def done(answer: asyncio.Future) -> None:
        if _inflight.get(key) is lookup:
            _inflight.pop(key, None)
        if not answer.cancelled():
            answer.exception()  # a refused caller may have stopped waiting; mark the outcome retrieved
    return done


async def url_host_is_public(url: object) -> bool:
    """host_is_public for a whole URL (a str or an httpx.URL), resolved off the event loop. Raises
    AddressLookupTimedOut as host_is_public_async does."""
    try:
        host = urlsplit(str(url)).hostname or ""
    except ValueError:
        return False
    return await host_is_public_async(host)


_ATTEMPT_DELAY_S = 0.25


class _PinnedBackend(httpcore.AsyncNetworkBackend):
    """Dials only an address the check accepted, so a name cannot answer one address to the check
    and another to the connection. TLS and the Host header still carry the name."""

    def __init__(self, inner: httpcore.AsyncNetworkBackend, *, always: bool):
        self._inner = inner
        self._always = always

    async def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
        from ...config import get_settings
        if not (self._always or get_settings().proxy_ssrf_check):
            return await self._inner.connect_tcp(host, port, timeout, local_address, socket_options)
        try:
            with anyio.fail_after(timeout):
                addresses = await public_addresses_async(host)
                if not addresses:
                    raise httpcore.ConnectError("upstream host resolves to a non-public address")
                return await self._first_to_connect(addresses, port, local_address, socket_options)
        except AddressLookupTimedOut:
            raise httpcore.ConnectTimeout("upstream host address lookup timed out") from None
        except TimeoutError:
            raise httpcore.ConnectTimeout("upstream connection timed out") from None

    async def _first_to_connect(self, addresses, port, local_address, socket_options):
        """Happy Eyeballs (RFC 8305) over the accepted addresses: each attempt starts once the one
        before it fails or has had `_ATTEMPT_DELAY_S`; the first connection wins, the rest close."""
        winner: httpcore.AsyncNetworkStream | None = None
        failures: list[Exception] = []
        started = [anyio.Event() for _ in addresses]
        failed = [anyio.Event() for _ in addresses]

        async def attempt(i: int) -> None:
            nonlocal winner
            if i:
                await started[i - 1].wait()
                with anyio.move_on_after(_ATTEMPT_DELAY_S):
                    await failed[i - 1].wait()
            started[i].set()
            try:
                stream = await self._inner.connect_tcp(addresses[i], port, None, local_address, socket_options)
            except (httpcore.ConnectError, httpcore.ConnectTimeout, OSError) as exc:
                failures.append(exc)
                failed[i].set()
                return
            if winner is None:
                winner = stream
                group.cancel_scope.cancel()
            else:
                with anyio.CancelScope(shield=True):
                    await stream.aclose()

        async with anyio.create_task_group() as group:
            for i in range(len(addresses)):
                group.start_soon(attempt, i)
        if winner is not None:
            return winner
        raise failures[-1]

    async def sleep(self, seconds: float) -> None:
        await self._inner.sleep(seconds)


def pinned_transport(*, always: bool = False, **kwargs) -> httpx.AsyncHTTPTransport:
    """An httpx transport whose every new connection goes through the call-time check: only while
    `proxy_ssrf_check` is on, or always with `always=True`."""
    transport = httpx.AsyncHTTPTransport(**kwargs)
    # httpx offers no public way to give httpcore's pool a network backend.
    pool = transport._pool
    pool._network_backend = _PinnedBackend(pool._network_backend, always=always)
    return transport
