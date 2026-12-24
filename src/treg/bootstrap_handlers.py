"""Application-wide HTTP exception adapters owned by the composition boundary."""

from __future__ import annotations

from typing import Any

from fastapi import Request
from fastapi.exception_handlers import http_exception_handler
from fastapi.responses import JSONResponse
from sqlalchemy.exc import DBAPIError
from starlette.exceptions import HTTPException as StarletteHTTPException

from . import analytics, call_variant
from .application import old_calls
from .application.call.types import ClientInfo
from .call_surface import split_call_path
from .client_identity import _norm_client, mcp_host_of
from .config import get_settings
from .infra.db import ReportBusy, is_db_busy
from .routers import call_request

# The token refusals `domain/identity/access.py` raises; their bodies carry `hint` (interface/api.md).
_TOKEN_REFUSALS = frozenset({"not authenticated", "invalid token", "revoked key", "disabled key"})


# create_app supplies the call-specific compensation callback before registering these adapters.
_stamp_call_exit: Any = None


SATURATED = {"detail": "treg's database pool is saturated — retry in a moment", "treg_saturated": True}
SATURATED_HEADERS = {"Retry-After": "2"}


def token_refusal(detail: object) -> dict | None:
    """The body of a token refusal (`domain/identity/access.py`): its `hint` names the way back in
    (interface/api.md). None for any other refusal."""
    if not (isinstance(detail, str) and detail in _TOKEN_REFUSALS):
        return None
    base = get_settings().public_url.rstrip("/")
    if detail == "disabled key":
        return {"detail": detail, "hint": (
            "Signing in again does not enable it, but `treg login` lets you pick another team. "
            f"A team admin can enable it in Team > API Keys: {base}/app#orgs/keys"
        )}
    return {"detail": detail, "hint": f"Sign in with `treg login`, or use a current key from {base}."}


def capture_call_intake_failure(method: str, client: ClientInfo, *, surface: str) -> None:
    """Report a call that failed before treg could resolve its caller."""
    props = {
        "status_code": 503,
        "outcome": "gateway_failed",
        "failure_kind": "db_pool",
        "phase": "caller_identity",
        "surface": surface,
        "client": client.name,
        "method": method,
        "user_agent": client.user_agent[:100],
        "ua_family": _norm_client(client.user_agent),
    } | mcp_host_of(client)
    analytics.capture("treg-server", "call_intake_failed", props)


async def _db_error(request: Request, exc: DBAPIError) -> JSONResponse:
    """A SQLAlchemy `DB_BUSY_WRAPPERS` error: busy when it carries a refused connection, otherwise
    unchanged (the error continues to the server-error 500 as it did before)."""
    if not is_db_busy(exc):
        raise exc
    return await _pool_saturated(request, exc)


async def _pool_saturated(request: Request, exc: Exception) -> JSONResponse:
    """The DB pool had no connection to give within `pool_timeout` (db.py), or the database refused a
    new one (`DB_BUSY_ERRORS`). That is treg being
    saturated, not the caller's fault and not the provider's — so say so, typed, and fast. Before this
    handler the same condition escaped request handling and surfaced as a bare
    `500 Internal Server Error` after a 30 s wait, which an agent cannot tell from a provider bug.
    `treg_saturated` is the key a retrying client should branch on; `Retry-After` is how long to wait
    before doing so."""
    analytics.capture_fault(exc, component="db_pool")
    resp = JSONResponse(SATURATED, status_code=503, headers=SATURATED_HEADERS)
    if getattr(request.state, "sponsored_forwarded", False):
        resp.headers[call_variant.SPONSORED_OUTCOME] = "db_pool"
    # A saturation 503 is answered HERE, not through `_mark_treg_own_errors`, so it needs its own
    # join key, row and label release. Without them the one failure mode a burst actually produces
    # is the one a caller cannot report and `/calls` cannot show. `X-Treg-Error` stays off:
    # the typed `treg_saturated` flag above is this exit's signal, and the header is documented as
    # the HTTPException handler's (interface/api.md).
    if call_path := split_call_path(request.url.path):
        if hasattr(request.state, "call_identity"):
            await _stamp_call_exit(request, resp, 503, failure_kind="db_pool")
        else:
            request.state.call_failure_kind = "db_pool"
            capture_call_intake_failure(request.method, call_request.split(request.headers.raw)[1],
                                        surface=call_path[0])
            await _stamp_call_exit(request, resp, 503)
    return resp


def report_busy(exc: ReportBusy) -> dict:
    """The shared HTTP and MCP error body for a retryable report failure."""
    return {"detail": "this report is busy — retry in a moment", "report_busy": exc.reason}


async def _report_busy(request: Request, exc: ReportBusy) -> JSONResponse:
    """Ask the client to retry the report without recording a `db_pool` fault."""
    return JSONResponse(report_busy(exc), status_code=429, headers={"Retry-After": "2"})


async def _old_calls_unavailable(request: Request, exc: old_calls.OldCallsUnavailable) -> JSONResponse:
    return JSONResponse({"detail": old_calls.UNAVAILABLE}, status_code=503,
                        headers={"Retry-After": str(old_calls.RETRY_AFTER_S)})


async def _mark_treg_own_errors(request: Request, exc: StarletteHTTPException):
    """Tag treg's own call-surface refusals with `X-Treg-Error`, then answer as before.

    A caller cannot otherwise tell a treg 404 ("no tool registered for that host") from the vendor's
    own 404 — both are a status code and some JSON. The local proxy needs that distinction to explain
    a failure without ever rewriting a real vendor response, and an agent reading a raw 403 needs to
    know whether to fix its request or ask an admin. The header is only ever ADDED; the status and
    `detail` are untouched, and a client that ignores it sees exactly what it saw before.

    A token refusal also carries a top-level `hint` naming the way back in, on every route: scripts,
    older CLIs and agents print the body verbatim, so the body is the one place all of them read."""
    if exc.status_code == 401 and (body := token_refusal(exc.detail)) is not None:
        resp = JSONResponse(body, status_code=401,
                            headers={**(exc.headers or {}), "X-Treg-Error-Code": exc.detail.replace(" ", "_")})
    else:
        resp = await http_exception_handler(request, exc)
    if split_call_path(request.url.path):
        resp.headers["X-Treg-Error"] = "1"
        # Refusals that raised before the handler's own audit ran (bad token, unknown tool, ACL,
        # deny rule, daily cap) would otherwise leave NO row, and no id to report. Here because this is the ONE place every refusal
        # passes through; the handler has a dozen raise points and stamping at each would be a dozen
        # chances to miss one.
        await _stamp_call_exit(request, resp, exc.status_code)
    return resp


_pool_saturated.__module__ = "treg.api"
_db_error.__module__ = "treg.api"
_mark_treg_own_errors.__module__ = "treg.api"
