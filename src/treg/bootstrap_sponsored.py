"""The sponsored service: the same treg as a separate process that serves only the sponsored calls
the main service forwards, and a health check (docs/context/architecture/policy-extensions.md,
"The sponsored service").

    uvicorn --factory treg.bootstrap_sponsored:create_sponsored_app --host 0.0.0.0 --port $PORT
"""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.responses import Response

from . import analytics, audit, bootstrap, bootstrap_handlers, call_events, policy
from .application.call import first_free_call, keyslots
from .application.call import sponsored as sponsored_call
from .application.call import segment_lookup
from .application.call import route_rules as route_rules_app
from .application.call import suppression as suppression_app
from .bootstrap_http import _BodyDecodeMiddleware
from .config import get_settings
from .domain.capacity import rate_observe
from .ids import new_sponsored_call_id
from .infra import kv, org_endpoint_quota, org_traffic, process_memory, provider_rate, request_cpu
from .infra.db import DB_BUSY_ERRORS, DB_BUSY_WRAPPERS, announce_process, log_connection_budget, trim_idle_connections, verify_db
from .infra.loop_stall import start_loop_stall_watch, stop_loop_stall_watch
from .infra.structured_logging import apply_access_log
from .routers import call as call_routes
from .routers import sponsored as sponsored_routes

ROLE = "sponsored"

Handler = Callable[[Request, Exception], Awaitable[Response]]


def _unrecorded(handler: Handler) -> Handler:
    """`handler`, for an exit that keeps no call record: it still carries a call id, a sponsored one,
    and logs its call error."""
    async def answer(request: Request, exc: Exception) -> Response:
        request.state.call_unrecorded = True
        if not getattr(request.state, "call_ref", ""):
            request.state.call_ref = new_sponsored_call_id()
        return await handler(request, exc)
    return answer


@asynccontextmanager
async def _lifespan(app: FastAPI):
    settings = get_settings()
    apply_access_log(settings.access_log)
    async with request_cpu.metering(settings.request_cpu_log):
        log = logging.getLogger("treg")
        await verify_db()
        log_connection_budget()
        announce_process(ROLE)
        if kv.configured() and not await kv.store().ping():
            log.warning("kv configured but unreachable at startup")
        await route_rules_app.warm()
        await segment_lookup.warm()
        await suppression_app.warm()
        app.state.http = bootstrap.upstream_http_client()
        workers = [task for task in (
            asyncio.create_task(suppression_app.keep_fresh()) if suppression_app.enabled() else None,
            asyncio.create_task(segment_lookup.keep_fresh()) if segment_lookup.enabled() else None,
            asyncio.create_task(trim_idle_connections()),
            asyncio.create_task(process_memory.report()),
            asyncio.create_task(bootstrap.pool_gauge()) if analytics.enabled() else None,
            asyncio.create_task(rate_observe.flush_worker()) if rate_observe.enabled() else None,
        ) if task is not None]
        if settings.stack_sample_at:
            from .infra import stack_sample
            workers.append(asyncio.create_task(stack_sample.run(
                settings.stack_sample_at, settings.stack_sample_s, settings.stack_sample_hz, scope=ROLE)))
        fault_handler = analytics.install_fault_handler()
        analytics.capture_service_started(ROLE)
        traffic_reporting = org_traffic.start_reporting()
        stall_watch = None
        try:
            with bootstrap.frozen_startup_heap():
                stall_watch = start_loop_stall_watch()
                yield
        finally:
            try:
                await policy.drain_sponsor_finishes()
                await first_free_call.drain()
                for task in workers:
                    task.cancel()
                await asyncio.gather(*workers, return_exceptions=True)
                await audit.drain()
                await call_events.drain()
                if rate_observe.enabled():
                    rate_observe.flush()
                await analytics.drain()
                await app.state.http.aclose()
                await provider_rate.drain()
                await kv.close()
                await org_endpoint_quota.close()
            finally:
                if traffic_reporting:
                    org_traffic.stop_reporting()
                try:
                    await stop_loop_stall_watch(stall_watch)
                finally:
                    analytics.remove_fault_handler(fault_handler)


def create_sponsored_app() -> FastAPI:
    settings = get_settings()
    if not settings.sponsored_forward_token:
        raise RuntimeError("TREG_SPONSORED_FORWARD_TOKEN is not set: the sponsored service answers only "
                           "requests the main service forwards with it")
    bootstrap.configure_table_price()
    from .domain.catalog import store as catalog_store
    from .domain.governance import access as access_policy
    access_policy.configure_catalog_ids(lambda name: name in catalog_store.load().by_id)
    keyslots.check_accounts()
    bootstrap.configure_provider_labels()
    bootstrap.configure_key_usage()

    app = FastAPI(title="treg sponsored calls", version="0.0.1", lifespan=_lifespan,
                  openapi_url=None, docs_url=None, redoc_url=None)
    app.state.role = ROLE
    app.state.sponsored_callers = sponsored_routes.SponsoredCallers()
    app.add_middleware(_BodyDecodeMiddleware)
    app.add_middleware(org_traffic.RequestLogMiddleware)
    app.add_middleware(request_cpu.RequestCpuMiddleware)
    bootstrap_handlers._stamp_call_exit = call_routes._stamp_call_exit
    for busy in DB_BUSY_ERRORS:
        app.add_exception_handler(busy, _unrecorded(bootstrap_handlers._pool_saturated))
    for wrapper in DB_BUSY_WRAPPERS:
        app.add_exception_handler(wrapper, _unrecorded(bootstrap_handlers._db_error))
    app.add_exception_handler(StarletteHTTPException, _unrecorded(bootstrap_handlers._mark_treg_own_errors))
    app.add_api_route("/call/{rest:path}", sponsored_routes.sponsored_call, methods=list(sponsored_call.METHODS))
    app.add_api_route("/healthz", sponsored_routes.healthz, methods=["GET"])
    app.state.extensions = policy.load_extensions(app, settings.required_extensions)
    bootstrap.check_sponsored_endpoints()
    return app
