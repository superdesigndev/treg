---
title: Application composition and deployment roles
status: shipped
sources:
  - src/treg/bootstrap.py
  - src/treg/bootstrap_handlers.py
  - src/treg/bootstrap_sponsored.py
  - src/treg/bootstrap_http.py
  - src/treg/worker.py
  - src/treg/infra/money_trace_runner.py
  - src/treg/infra/loop_stall.py
  - src/treg/infra/process_memory.py
  - src/treg/infra/stack_sample.py
  - src/treg/infra/money_admission_reporting.py
  - src/treg/call_surface.py
  - src/treg/application/connect.py
  - src/treg/domain/identity/mcp_oauth.py
  - src/treg/domain/identity/session.py
  - src/treg/routers/admin.py
  - src/treg/routers/auth.py
  - src/treg/routers/billing.py
  - src/treg/routers/call.py
  - src/treg/routers/connections.py
  - src/treg/routers/onboard.py
  - src/treg/routers/orgs.py
  - src/treg/routers/resources.py
  - src/treg/routers/referrals.py
  - src/treg/routers/web.py
  - scripts/dump_surface.py
  - tests/test_app_roles.py
related:
  - architecture/import-boundaries.md
  - interface/api.md
  - architecture/mcp-oauth.md
  - ops/deploy.md
---

# Application composition

`bootstrap.create_app(role)` is the composition root; `api.py` calls it once so the deployed
`treg.api:app` import path stays the `all` role. Installed [policy extensions](policy-extensions.md)
load last, so an extension's `install` sees the finished app.

Registration order (middleware, exception handlers, mounts, routes) is part of the compatibility
surface: `scripts/dump_surface.py` snapshots it, and a change to the snapshot for `role="all"` must be
intentional.

## Roles

`app.state.role_manifest` lists each role's routes, background tasks and startup checks;
`tests/test_app_roles.py` pins them. `dataplane` serves the calling surfaces (`/call/`,
[`/table/`](table.md), [`/tasks/`](tasks.md)) and MCP; `control` serves everything else, including OAuth
issuance; `all` serves both. Every `api.router` route belongs to exactly one of
`_CONTROL_ROUTE_KEYS` or `_DATAPLANE_ROUTE_KEYS`, and app creation fails on an unclassified, stale,
duplicate or doubly owned key, so a new route cannot silently widen the dataplane.

The sponsored service is not a role of `create_app`: `bootstrap_sponsored.create_sponsored_app`
builds its own app with the call route and a health check only, and reuses the same exception
handlers, except that none of its exits writes a call record ([policy
extensions](policy-extensions.md), "The sponsored service").
Only a verified forward sets `request.state.sponsored_forwarded`, allowing `_pool_saturated`
to identify a database failure to the main service even during caller lookup.

MCP is calling traffic and stays on the dataplane; it only validates tokens. Token issuance (consent
pages, `/oauth/*`) stays on control. `domain.identity.session` is therefore used by both roles.

No role lifespan writes schema, backfills data or provisions the local single user. Backfills run in
`python -m treg upgrade`; `python -m treg` adds single-user provisioning before Uvicorn starts. An
operator serving the raw ASGI app must run the upgrade command on every release.

## Lifespan

- Shutdown cancels and awaits every started background worker before draining Arena, audit and
  analytics or closing the shared HTTP client, so database rollback and close finish before
  event-loop teardown.
- The catalog's endpoint-observation reader is one process-local `CachedEndpointObservationReader`
  per app, shared by the HTTP catalog routes and MCP, reading through
  `background_session_maker`. It never awaits its source on the request path (a miss returns empty and
  schedules a refresh), so `callrecord` aggregates stay off the API pool.
- When the archive uses R2, object-store configuration is validated before DB verification and does
  no object I/O at startup (see [archive](archive.md)). Tests inject a store through
  `create_app(..., archive_object_store=...)`.
- `infra.money_trace_runner` runs on every role regardless of analytics settings; it stops after
  money-producing background work drains. Its records are defined in
  [data-model](data-model.md#product-analytics-writer-analyticspy).
- Each web worker collects and freezes the startup heap just before serving, so full collections
  skip long-lived startup objects. Only the lifespan that froze it unfreezes it on exit.
  Freezing again while serving would also pin objects created by requests.
- `infra.loop_stall` starts after that collection. Once a minute per worker, `loop_lag` reports the
  longest delay beyond the heartbeat interval (`max_lag_ms`), the number of delays over 100 ms
  (`over_100ms`), and the count and longest duration of generation-2 collections (`full_gc_count`,
  `max_gc_ms`). The loop also queues each gap of at least `STALL_SECONDS` between beats as one
  `loop_stall_end`, measured on the loop's own clock (the stall plus at most one heartbeat), even
  when nothing saw it in progress. A daemon thread writes `loop_stall` with the loop thread's stack
  once the stamp is `STALL_SECONDS` old. Lines go straight to the stderr descriptor, not through
  `logging`, so a full pipe blocks only that thread and holds no lock that request logs or
  interpreter shutdown need. It does not use the process-wide faulthandler timer. A watcher that
  woke late (C code held the GIL) marks its stack `stack_reliable: false`. It never raises into
  startup or shutdown.
- The main and sponsored services both meter [CPU by kind of request](org-traffic.md#cpu-by-kind-of-request)
  when `TREG_REQUEST_CPU_LOG` is on. Both need `RequestCpuMiddleware` to attribute work to requests.
- On Linux, `infra.process_memory` writes one `process_memory` line per minute for each worker of
  both services.
  `rss_mb` rising with `malloc_used_mb` or `python_blocks` means the process still holds the memory;
  rising with `malloc_free_mb` means it was freed and glibc kept it. Python's small objects have
  their own allocator, so they show in `python_blocks`, not in the `malloc_*` fields.
- `infra.stack_sample` says which code uses the event loop's CPU, on one worker per service, for
  at most `MAX_RUN_S`. It is off, and not even imported, while `TREG_STACK_SAMPLE_AT` (a UTC start
  time) is empty; `TREG_STACK_SAMPLE_S` and `TREG_STACK_SAMPLE_HZ` can only shorten the run or lower
  `MAX_HZ`. It never starts on the control role or without `TREG_KV_URL`.
  - At the start time, or when it starts inside the window, each worker asks the shared store once.
    Only the first worker to use each key samples. The main service uses `_CLAIM_KEY` and the sponsored
    service appends `:sponsored` so the two can sample independently. A store that does not answer
    starts nobody. The claim lasts until the window ends and is not given back: if the sampling worker
    is replaced, no other takes over, and a run with another start time must begin after the window.
    A worker that does not sample says why in one `not_started` line (`already_claimed` for the rest
    of that service).
  - It ends at the window's end, when its own CPU passes `COST_LIMIT` of the time it has run, or at
    shutdown. The loop and the sampler's thread both check the limits. To end it early, replace the
    worker; clearing the setting only matters to workers that start later. Stopping clears the timer,
    ignores SIGPROF (which discards a late one, whose default action would end the process), then puts
    back the action it found. Under extreme load Python may print "Signal 27 ignored due to race
    condition" once at the stop; it is harmless. It does not start when something else uses SIGPROF or its timer.
  - The timer is not inherited by child processes, and `exec` resets the handler. System calls restart
    (`SA_RESTART`); Python retries the ones that never do.
  - Lines are `stack_sample {json}` on stderr, one report a minute of at most `_REPORT_LINES` lines:
    `head`, then shares of the loop's CPU by `packages`, `own` and `inclusive` function time and
    `paths` (innermost frame first), and `threads_ms`, the other threads' CPU (Linux only). A function
    is `module:name:line`, the line being where it is defined; code made at run time is `generated`.
    `ruler_ms` times a fixed piece of Python, to compare machines.
  - Python runs a signal handler only between steps of Python code, so time inside C code is charged
    to the Python function that called it or to the next one to start. Trust `inclusive`, `paths` and
    `packages` before the last function in `own`.

## HTTP middleware

Every app-wide middleware in `bootstrap_http.py` is pure ASGI. Do not reintroduce
`BaseHTTPMiddleware.call_next()`: an MCP client may disconnect while its stateless transport ends
without a response, which must stay a normal end of a dead connection rather than a 500. Uvicorn
still sends a 500 when an app returns without starting a response on a live connection, so pure ASGI
does not hide a genuine missing-response bug. `_DevTitleMiddleware` is registered only when
`Settings.local_dev` is true; the surface snapshot omits it. `SponsoredForwardMiddleware`
(`routers/sponsored_forward.py`) is registered first, so it runs innermost, on the roles that serve
`/call/` ([policy extensions](policy-extensions.md), "Forwarding"). `AffiliateClickMiddleware`
(`routers/signup_cookies.py`) runs on every role but the dataplane and skips the calling paths
([affiliates](affiliates.md), "Click").

`call_surface.split_call_path` lets the pool-saturation and HTTP-exception handlers in
`bootstrap_handlers.py` treat `/call/` and `/table/` alike (call id, audit,
idempotency release). A pool timeout before caller identity is resolved emits `call_intake_failed`
rather than a `tool_called` failure, so it does not change the admitted-call population.

## MCP paths

The all and dataplane roles mount one MCP transport at `/mcp` and enter `mcp_lifespan` once.
Hosted Claude strips trailing slashes and does not follow redirects. `NormalizeMCPPath` rewrites
`/mcp`, `/mcp/`, `/mcp/v2` and `/mcp/v2/` to `/mcp/` before routing. Both legacy discovery URLs
serve the [same OAuth metadata](mcp-oauth.md) as `/mcp/`.

## Route cloning

Each `create_app` call must produce an independent app whose dependency overrides belong to it.
`_include_routes` shallow-clones every `APIRoute`, points its override provider at the new app and
rebuilds its handler. FastAPI's `include_router()` is avoided because its `_IncludedRouter` wrapper
would change route inspection and the surface snapshot. A route with a server-rendered view gets
its ASGI app wrapped there too (`routers.view.wrap`, [api](../interface/api.md) "Views"); the route
object, and so the snapshot, is unchanged.
