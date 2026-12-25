from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from typing import Any, AsyncIterator, Iterator, Mapping, Optional, Sequence, Union
from urllib.parse import parse_qs, quote, unquote, urlsplit

import httpx

from ._version import __version__

DEFAULT_BASE_URL = "https://treg.to"
DEFAULT_TIMEOUT = 120.0

QueryValue = Union[str, int, float, bool, None, Sequence[Union[str, int, float, bool]]]


class TregError(Exception):
    """A non-2xx answer: treg's own refusal (``code`` is its kind) or the provider's error,
    relayed as the provider sent it (``code`` is None)."""

    def __init__(self, status: int, body: Any, headers: httpx.Headers):
        self.status = status
        self.body = body
        self.headers = headers
        # A provider's own error, relayed: its body is not treg's.
        relayed = "x-treg-call-id" in headers and (
            "x-treg-error" not in headers or "x-treg-idempotent-replay" in headers)
        self.code = None if relayed else _error_code(body) or headers.get("x-treg-error-code")
        self.call_id = headers.get("x-treg-call-id")
        super().__init__(f"treg {status}{' ' + self.code if self.code else ''}: {_error_text(body)}")


def _is_code(error: Any) -> bool:
    """``error`` holds a code (``route_max_cost``) or, on some refusals, a sentence."""
    return isinstance(error, str) and len(error.split()) == 1


def _error_code(body: Any) -> Optional[str]:
    if isinstance(body, dict):
        if _is_code(body.get("error")):
            return body["error"]
        detail = body.get("detail")
        if isinstance(detail, dict) and _is_code(detail.get("error")):
            return detail["error"]
    return None


def _error_text(body: Any) -> str:
    if isinstance(body, str):
        return body[:300]
    if isinstance(body, dict):
        detail = body.get("detail", body.get("message", body.get("error")))
        if isinstance(detail, str):
            return detail
        if isinstance(detail, dict):
            text = detail.get("detail", detail.get("message"))
            if isinstance(text, str):
                return text
            error = detail.get("error")
            if isinstance(error, str) and not _is_code(error):
                return f"{error} ({detail['hint']})" if isinstance(detail.get("hint"), str) else error
            if isinstance(error, dict) and isinstance(error.get("message"), str):
                return error["message"]
    return json.dumps(body, default=repr)[:300]


@dataclass
class CallResult:
    status: int
    headers: httpx.Headers
    data: Any
    """The parsed JSON body, text, or ``bytes`` for anything else (audio, images, files)."""
    call_id: Optional[str]
    """Store this: ``calls.get(call_id)`` and ``calls.result(call_id)`` resolve it later."""
    cost_micro: int
    """What this call cost in micro-USD (1e-6 USD); 0 when it was not billed."""
    upstream_failed: Optional[str] = None
    """Set when the provider answered 2xx but its body reports a failure; ``data`` holds that body."""


@dataclass
class ConnectReturn:
    status: str
    provider: Optional[str]
    reason: Optional[str]


def parse_connect_return(url: str) -> Optional[ConnectReturn]:
    """Read the outcome treg appends to your ``return_url`` when it sends your end user back."""
    params = parse_qs(urlsplit(url).query)
    status = (params.get("treg_connect") or [None])[0]
    if status not in ("connected", "failed"):
        return None
    return ConnectReturn(status=status, provider=(params.get("provider") or [None])[0],
                         reason=(params.get("reason") or [None])[0])


def _seg(value: str) -> str:
    """One id as one path segment: ``.`` and ``..`` would name another path."""
    if value in ("", ".", ".."):
        raise ValueError(f"not an id: {value!r}")
    return quote(value, safe="")


def _call_path(target: str) -> str:
    """``/call/<target>``, refusing a ``.`` or ``..`` segment at any depth of percent-encoding: it
    would send the token to another route. URL parsing may read ``\\`` as ``/`` and drop tabs,
    newlines and outer spaces."""
    rest = target.lstrip("/")
    path = re.split(r"[?#]", rest, maxsplit=1)[0]
    for _ in range(4):
        if not path or any(re.sub(r"[\x00-\x20]", "", s) in (".", "..") for s in re.split(r"[/\\]", path)):
            break
        decoded = unquote(path)
        if decoded == path:
            return "/call/" + rest
        path = decoded
    raise ValueError(f"not a tool or path: {target!r}")


def _query(params: Optional[Mapping[str, QueryValue]]) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    for key, value in (params or {}).items():
        if value is None:
            continue
        for v in value if isinstance(value, (list, tuple)) else [value]:
            out.append((key, ("true" if v else "false") if isinstance(v, bool) else str(v)))
    return out


# An answer of any other type (audio, images, files) stays bytes.
_TEXT = re.compile(r"^text/|[/+]xml|javascript|urlencoded|yaml")


def _parse(response: httpx.Response) -> Any:
    if not response.content:
        return None
    content_type = response.headers.get("content-type", "text/plain").lower()
    if "json" in content_type:
        try:
            return response.json()
        except ValueError:
            return response.text
    return response.text if _TEXT.search(content_type) else response.content


# The default of ``end_user``: a team call. None is a missing id, and raises.
_TEAM: Any = object()


def _end_user_id(value: str) -> str:
    """A missing id must not turn an end user's call into a call on the team's own account."""
    if not isinstance(value, str) or not value.strip():
        raise ValueError("end_user must be your end user's id, not blank")
    return value


def _call_headers(end_user, meta, max_cost_usd, idempotency_key, headers) -> httpx.Headers:
    # Case-insensitive, so a header the caller spelled another way is replaced, never sent beside.
    out = httpx.Headers(dict(headers or {}))
    if end_user is not _TEAM:
        out["X-Treg-End-User"] = _end_user_id(end_user)
    if meta:
        out["X-Treg-Meta"] = ", ".join(f"{k}={v}" for k, v in meta.items())
    if max_cost_usd is not None:
        out["X-Treg-Route-Max-Cost"] = str(max_cost_usd)
    if idempotency_key:
        out["Idempotency-Key"] = idempotency_key
    return out


def _result(response: httpx.Response) -> CallResult:
    return CallResult(status=response.status_code, headers=response.headers, data=_parse(response),
                      call_id=response.headers.get("x-treg-call-id"),
                      cost_micro=int(response.headers.get("x-treg-cost-micro") or 0),
                      upstream_failed=response.headers.get("x-treg-upstream-failed"))


def _connect_body(provider, capability, return_url, label) -> dict:
    body = {"provider": provider, "capability": capability, "return_url": return_url, "label": label}
    return {k: v for k, v in body.items() if v is not None}


def _list_params(after, limit, q, provider, attention) -> dict:
    return {"after": after, "limit": limit, "q": q or None, "provider": provider or None,
            "attention": "true" if attention else None}


# The default of a limit: leave it as it is. None follows the team's limit.
_KEEP: Any = object()


def _limits_body(daily_cap_micro, calls_per_day) -> dict:
    body = {"daily_cap_micro": daily_cap_micro, "calls_per_day": calls_per_day}
    return {k: v for k, v in body.items() if v is not _KEEP}


class _Base:
    def __init__(self, token: Optional[str], base_url: Optional[str], org: Optional[str],
                 headers: Optional[Mapping[str, str]]):
        self.token = token if token is not None else os.environ.get("TREG_TOKEN", "")
        self.base_url = (base_url or os.environ.get("TREG_URL") or DEFAULT_BASE_URL).rstrip("/")
        self.org = org
        self._headers = httpx.Headers({"User-Agent": f"treg-sdk-python/{__version__}"})
        self._headers.update(dict(headers or {}))
        if self.token:
            self._headers["X-Treg-Token"] = self.token
        if org:
            self._headers["X-Treg-Org"] = org

    def mcp_config(self, end_user: str = _TEAM) -> dict:
        """The MCP server address and headers for an agent runtime. With ``end_user``, every tool
        call acts as that end user; the model cannot pick or change the account."""
        headers = {"Authorization": f"Bearer {self.token}"}
        if self.org:
            headers["X-Treg-Org"] = self.org
        if end_user is not _TEAM:
            headers["X-Treg-End-User"] = _end_user_id(end_user)
        return {"url": f"{self.base_url}/mcp/", "headers": headers}

    def _build(self, method: str, path: str, *, params=None, json_body=None, content=None,
               headers=None) -> dict:
        merged = self._headers.copy()
        merged.update(headers)
        # httpx's own `params` would replace a query already in the path.
        url = self.base_url + path.partition("#")[0]
        if query := str(httpx.QueryParams(_query(params))):
            url += ("&" if "?" in url else "?") + query
        # Never follow a redirect: it would resend X-Treg-Token to wherever an upstream points.
        kwargs: dict[str, Any] = {"method": method, "url": url, "headers": merged,
                                  "follow_redirects": False}
        if content is not None:
            kwargs["content"] = content
        elif json_body is not None:
            kwargs["content"] = json.dumps(json_body).encode()
            merged.setdefault("Content-Type", "application/json")
        return kwargs


def _checked(response: httpx.Response) -> httpx.Response:
    if response.status_code >= 400:
        raise TregError(response.status_code, _parse(response), response.headers)
    return response


class Treg(_Base):
    """treg client. ``Treg()`` reads ``TREG_TOKEN`` and ``TREG_URL`` from the environment.

    Call tools with ``call``; manage your end users' connections with ``end_users``."""

    def __init__(self, token: Optional[str] = None, *, base_url: Optional[str] = None,
                 org: Optional[str] = None, headers: Optional[Mapping[str, str]] = None,
                 timeout: float = DEFAULT_TIMEOUT, http_client: Optional[httpx.Client] = None):
        super().__init__(token, base_url, org, headers)
        self._http = http_client or httpx.Client(timeout=timeout)
        self.end_users = EndUsers(self)
        self.catalog = Catalog(self)
        self.calls = Calls(self)

    def __enter__(self) -> "Treg":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def close(self) -> None:
        self._http.close()

    def _request(self, method: str, path: str, **kwargs) -> httpx.Response:
        return _checked(self._http.request(**self._build(method, path, **kwargs)))

    def _json(self, method: str, path: str, **kwargs) -> Any:
        return _parse(self._request(method, path, **kwargs))

    def call(self, target: str, *, method: Optional[str] = None,
             params: Optional[Mapping[str, QueryValue]] = None, json: Any = None,
             content: Optional[bytes] = None, end_user: str = _TEAM,
             meta: Optional[Mapping[str, str]] = None, max_cost_usd: Optional[float] = None,
             idempotency_key: Optional[str] = None,
             headers: Optional[Mapping[str, str]] = None) -> CallResult:
        """Call a catalog tool by id (``google-search-console.sites``), a provider path or one of
        your own tools. ``end_user`` acts as one of your end users; leave it out for a team call
        (None raises). Raises ``TregError`` on any
        non-2xx answer, the provider's errors included."""
        verb = method or ("POST" if json is not None or content is not None else "GET")
        return _result(self._request(
            verb.upper(), _call_path(target), params=params, json_body=json,
            content=content,
            headers=_call_headers(end_user, meta, max_cost_usd, idempotency_key, headers)))

    def for_end_user(self, end_user: str) -> "EndUserClient":
        """A client whose every call acts as one of your end users."""
        return EndUserClient(self, end_user)


class EndUserClient:
    def __init__(self, client: Treg, end_user: str):
        self._client = client
        self.end_user = _end_user_id(end_user)
        self.calls = Calls(client, self.end_user)
        """This end user's calls only."""

    def call(self, target: str, **kwargs) -> CallResult:
        return self._client.call(target, end_user=self.end_user, **kwargs)

    def connect(self, provider: str, **kwargs) -> dict:
        return self._client.end_users.connect(self.end_user, provider, **kwargs)

    def get(self) -> dict:
        return self._client.end_users.get(self.end_user)

    def set_limits(self, **kwargs) -> dict:
        return self._client.end_users.set_limits(self.end_user, **kwargs)

    def disconnect(self, provider: str) -> dict:
        return self._client.end_users.disconnect(self.end_user, provider)

    def remove(self) -> dict:
        return self._client.end_users.remove(self.end_user)

    def mcp_config(self) -> dict:
        return self._client.mcp_config(end_user=self.end_user)


class EndUsers:
    """Your end users and the accounts they connected through treg's apps."""

    def __init__(self, client: Treg):
        self._client = client

    def connect(self, end_user: str, provider: str, *, capability: Optional[str] = None,
                return_url: Optional[str] = None, label: Optional[str] = None) -> dict:
        """A one-time consent link (``consent_url``) for this end user. Make it on your backend.
        ``capability`` is how much to ask for, for example ``post``; it defaults to ``read`` where the
        provider has it."""
        return self._client._json("POST", f"/end-users/{_seg(end_user)}/connect",
                                  json_body=_connect_body(provider, capability, return_url, label))

    def list(self, *, after: Optional[str] = None, limit: Optional[int] = None, q: str = "",
             provider: str = "", attention: bool = False) -> dict:
        """One page, oldest first: ``end_users``, ``total`` and ``next`` (pass it as ``after``)."""
        return self._client._json("GET", "/end-users",
                                  params=_list_params(after, limit, q, provider, attention))

    def iterate(self, *, limit: Optional[int] = None, q: str = "", provider: str = "",
                attention: bool = False) -> Iterator[dict]:
        """Every match, page by page."""
        after = None
        while True:
            page = self.list(after=after, limit=limit, q=q, provider=provider, attention=attention)
            yield from page["end_users"]
            after = page.get("next")
            if not after:
                return

    def get(self, end_user: str) -> dict:
        """The end user's connections: ``account``, ``account_id``, granted ``capabilities``, status and
        expiry. No token material."""
        return self._client._json("GET", f"/end-users/{_seg(end_user)}")

    def set_limits(self, end_user: str, *, daily_cap_micro: Optional[int] = _KEEP,
                   calls_per_day: Optional[int] = _KEEP) -> dict:
        """Give one end user their own limits per UTC day: micro-USD (1e-6 USD) from your team's treg
        balance, and calls. None follows the team's limit, -1 is no limit, one you leave out stays.
        Needs an admin's token."""
        return self._client._json("PUT", f"/end-users/{_seg(end_user)}/limits",
                                  json_body=_limits_body(daily_cap_micro, calls_per_day))

    def disconnect(self, end_user: str, provider: str) -> dict:
        """Forget the end user's connection to one provider. It is not revoked at the platform."""
        return self._client._json(
            "DELETE", f"/end-users/{_seg(end_user)}/connections/{_seg(provider)}")

    def remove(self, end_user: str) -> dict:
        """Forget the end user and every connection they made."""
        return self._client._json("DELETE", f"/end-users/{_seg(end_user)}")


class Catalog:
    def __init__(self, client: Treg):
        self._client = client

    def pricing(self) -> dict:
        """Public catalog rates in USD, grouped by capability."""
        return self._client._json("GET", "/catalog/pricing")

    def search(self, q: str, *, limit: Optional[int] = None, free: bool = False) -> dict:
        """Find tools by the job they do. Each result has an id and a price. ``free=True`` lists
        only the tools this team may call with the ``:free`` variant."""
        return self._client._json("GET", "/catalog/search",
                                  params={"q": q, "limit": limit, "free": True if free else None})

    def get(self, endpoint_id: str) -> dict:
        """One tool: its parameters, method and an example."""
        return self._client._json("GET", f"/catalog/endpoints/{_seg(endpoint_id)}")


class Calls:
    def __init__(self, client: Treg, end_user: str = _TEAM):
        self._client = client
        self._headers = _call_headers(end_user, None, None, None, None)

    def get(self, call_id: str) -> dict:
        """The record of one call by its ``X-Treg-Call-Id``."""
        return self._client._json("GET", f"/calls/{_seg(call_id)}", headers=self._headers)

    def result(self, call_id: str) -> Any:
        """Read a stored answer in ``response["body_text"]`` or via its temporary ``download_url``.
        A routed call returns the raw provider answer identified by ``served_call_ref``.
        Otherwise ``note`` explains why the answer is unavailable. End users' own account
        answers are never stored."""
        return self._client._json("GET", f"/calls/{_seg(call_id)}/result",
                                  headers=self._headers)


# ---- async -------------------------------------------------------------------------------------


class AsyncTreg(_Base):
    """The same client for asyncio."""

    def __init__(self, token: Optional[str] = None, *, base_url: Optional[str] = None,
                 org: Optional[str] = None, headers: Optional[Mapping[str, str]] = None,
                 timeout: float = DEFAULT_TIMEOUT, http_client: Optional[httpx.AsyncClient] = None):
        super().__init__(token, base_url, org, headers)
        self._http = http_client or httpx.AsyncClient(timeout=timeout)
        self.end_users = AsyncEndUsers(self)
        self.catalog = AsyncCatalog(self)
        self.calls = AsyncCalls(self)

    async def __aenter__(self) -> "AsyncTreg":
        return self

    async def __aexit__(self, *exc) -> None:
        await self.close()

    async def close(self) -> None:
        await self._http.aclose()

    async def _request(self, method: str, path: str, **kwargs) -> httpx.Response:
        return _checked(await self._http.request(**self._build(method, path, **kwargs)))

    async def _json(self, method: str, path: str, **kwargs) -> Any:
        return _parse(await self._request(method, path, **kwargs))

    async def call(self, target: str, *, method: Optional[str] = None,
                   params: Optional[Mapping[str, QueryValue]] = None, json: Any = None,
                   content: Optional[bytes] = None, end_user: str = _TEAM,
                   meta: Optional[Mapping[str, str]] = None, max_cost_usd: Optional[float] = None,
                   idempotency_key: Optional[str] = None,
                   headers: Optional[Mapping[str, str]] = None) -> CallResult:
        verb = method or ("POST" if json is not None or content is not None else "GET")
        return _result(await self._request(
            verb.upper(), _call_path(target), params=params, json_body=json,
            content=content,
            headers=_call_headers(end_user, meta, max_cost_usd, idempotency_key, headers)))

    def for_end_user(self, end_user: str) -> "AsyncEndUserClient":
        return AsyncEndUserClient(self, end_user)


class AsyncEndUserClient:
    def __init__(self, client: AsyncTreg, end_user: str):
        self._client = client
        self.end_user = _end_user_id(end_user)
        self.calls = AsyncCalls(client, self.end_user)

    async def call(self, target: str, **kwargs) -> CallResult:
        return await self._client.call(target, end_user=self.end_user, **kwargs)

    async def connect(self, provider: str, **kwargs) -> dict:
        return await self._client.end_users.connect(self.end_user, provider, **kwargs)

    async def get(self) -> dict:
        return await self._client.end_users.get(self.end_user)

    async def set_limits(self, **kwargs) -> dict:
        return await self._client.end_users.set_limits(self.end_user, **kwargs)

    async def disconnect(self, provider: str) -> dict:
        return await self._client.end_users.disconnect(self.end_user, provider)

    async def remove(self) -> dict:
        return await self._client.end_users.remove(self.end_user)

    def mcp_config(self) -> dict:
        return self._client.mcp_config(end_user=self.end_user)


class AsyncEndUsers:
    def __init__(self, client: AsyncTreg):
        self._client = client

    async def connect(self, end_user: str, provider: str, *, capability: Optional[str] = None,
                      return_url: Optional[str] = None, label: Optional[str] = None) -> dict:
        return await self._client._json(
            "POST", f"/end-users/{_seg(end_user)}/connect",
            json_body=_connect_body(provider, capability, return_url, label))

    async def list(self, *, after: Optional[str] = None, limit: Optional[int] = None, q: str = "",
                   provider: str = "", attention: bool = False) -> dict:
        return await self._client._json("GET", "/end-users",
                                        params=_list_params(after, limit, q, provider, attention))

    async def iterate(self, *, limit: Optional[int] = None, q: str = "", provider: str = "",
                      attention: bool = False) -> AsyncIterator[dict]:
        after = None
        while True:
            page = await self.list(after=after, limit=limit, q=q, provider=provider,
                                   attention=attention)
            for end_user in page["end_users"]:
                yield end_user
            after = page.get("next")
            if not after:
                return

    async def get(self, end_user: str) -> dict:
        return await self._client._json("GET", f"/end-users/{_seg(end_user)}")

    async def set_limits(self, end_user: str, *, daily_cap_micro: Optional[int] = _KEEP,
                         calls_per_day: Optional[int] = _KEEP) -> dict:
        return await self._client._json("PUT", f"/end-users/{_seg(end_user)}/limits",
                                        json_body=_limits_body(daily_cap_micro, calls_per_day))

    async def disconnect(self, end_user: str, provider: str) -> dict:
        return await self._client._json(
            "DELETE", f"/end-users/{_seg(end_user)}/connections/{_seg(provider)}")

    async def remove(self, end_user: str) -> dict:
        return await self._client._json("DELETE", f"/end-users/{_seg(end_user)}")


class AsyncCatalog:
    def __init__(self, client: AsyncTreg):
        self._client = client

    async def pricing(self) -> dict:
        """Public catalog rates in USD, grouped by capability."""
        return await self._client._json("GET", "/catalog/pricing")

    async def search(self, q: str, *, limit: Optional[int] = None, free: bool = False) -> dict:
        return await self._client._json("GET", "/catalog/search",
                                        params={"q": q, "limit": limit, "free": True if free else None})

    async def get(self, endpoint_id: str) -> dict:
        return await self._client._json("GET", f"/catalog/endpoints/{_seg(endpoint_id)}")


class AsyncCalls:
    def __init__(self, client: AsyncTreg, end_user: str = _TEAM):
        self._client = client
        self._headers = _call_headers(end_user, None, None, None, None)

    async def get(self, call_id: str) -> dict:
        return await self._client._json("GET", f"/calls/{_seg(call_id)}", headers=self._headers)

    async def result(self, call_id: str) -> Any:
        """Read a stored answer, including a temporary ``download_url`` for file results."""
        return await self._client._json("GET", f"/calls/{_seg(call_id)}/result",
                                  headers=self._headers)
