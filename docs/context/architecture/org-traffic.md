---
title: Process-local organization traffic logs
status: shipped
sources:
  - src/treg/infra/org_traffic.py
  - src/treg/infra/request_cpu.py
  - src/treg/infra/structured_logging.py
  - src/treg/bootstrap.py
  - src/treg/bootstrap_sponsored.py
  - src/treg/routers/call.py
  - src/treg/routers/table.py
  - src/treg/mcp.py
  - src/treg/mcp_calls.py
  - src/treg/application/call/types.py
  - src/treg/application/call/service.py
  - tests/test_org_traffic.py
  - tests/test_access_log.py
  - tests/test_request_cpu.py
  - tests/test_org_concurrency.py
related:
  - architecture/org-flow-control.md
  - architecture/composition.md
  - architecture/proxy-model.md
---

# Organization traffic logs

`org_traffic.RequestLogMiddleware` emits one application-owned `request` JSON line per `/call/`
or `/table/` root, and each all/dataplane worker emits an `org_traffic_top`
summary per window. MCP's call tools and a hub tool's check run take the call road without a
request to these routes, so `mcp_calls` emits the same line through `org_traffic.adapter_call`, with
`surface` `call` and `adapter` the MCP tool (null for a check run). The Uvicorn access log cannot replace either: it has no
resolved Caller and never sees an MCP call.

## Logging setup

`structured_logging.get_logger` gives the named `treg.org_traffic`, `treg.org_flow_control`,
`treg.capacity_events` and `treg.call_errors` ([call events](call-events.md#failed-calls))
loggers a plain stderr handler only when they have none, so MCP's root console formatter neither
wraps nor duplicates them. Levels stay inherited and root logging is untouched, which means root
handlers, filters and formatting do not apply to these streams: customize them on the named
loggers, and keep each JSON record on one physical line.

## The server's own lines

`TREG_ACCESS_LOG=false` (on by default) stops two lines: Uvicorn's access line, and the MCP SDK's
"Terminating session", one per MCP request because the transport is stateless. For calls they
duplicate the `request` line, and on a host that limits log lines they can crowd out others. Uvicorn's
start, stop and error lines stay, as does everything else the MCP SDK logs.
`structured_logging.apply_access_log` runs in the lifespan of the main and the sponsored service, so
it holds in every worker however the server is started; a change needs a restart.

With it off, these answers leave no line in the app's log, so keep the access log or a proxy's
request log where they matter:

- everything outside `/call/` and `/table/`: pages, the dashboard, sign-in, the management API,
  health checks. An unhandled error there still logs its traceback.
- an MCP request that is neither a call tool's nor a 401: `tools/list`, a search, a 405.
- the client address of any request.

A call has its `request` line when auth refuses it, when it fails with an unhandled error, and when
the client leaves before the answer; the access log has no line for that last case.

## What a request line may carry

Attribution is the trusted `Caller` (`org_id`, `api_key_id`, null without a managed key or
resolved auth), never a caller-supplied header. Target, provider, credential tier and refusal kind
are scalars `CallContext` already resolved, copied with `describe`; no lookup is added just to fill
a log, and unresolved fields stay null. A routed or hub root names no provider, since its children
are separate calls. Overflow logs the answer the caller got (`platform-overflow`), not the direct
attempt. `call_ref` is this root context's id; an idempotent replay logs its own `call_ref` and the
original id in `replay_of`.

Never add paths, query strings, headers, IPs, user agents, names, emails, credential values,
bodies or exception text, and never add counter dimensions from these fields.

`mcp_adapter` labels `_call_impl` and `_call_media_impl`; the underlying HTTP root owns the single
request line and counter. Adapter preflight exits and eager MCP 401 challenges log a null org and
are not aggregated. A sponsored forward refused by the main service supplies its `failure_kind`
to the MCP request line without a caller lookup. Children (routing, verification, overflow, hub
steps) never count as roots;
direct `/hub/run`, provider-resource, arena and background work are out of scope.

## CPU by kind of request

With `TREG_REQUEST_CPU_LOG` on (off by default), each web worker writes one `request_cpu` line a
minute. It answers which requests use the event loop's one core, which no per-process figure can.

- `kinds` maps a kind to `[requests ended, CPU ms]`: `call`, `call routed` (`treg.*`), `table`,
  `mcp <tool or method>`, else the route template. Names come from fixed sets, never from a request.
- `infra.request_cpu` wraps every task on the loop and charges each step to the request whose context
  the task inherited, so children and work left running behind an answer count as that request's.
  Work still running a full window after its request ended is `background`, as are the server's own
  workers. A request the app sends itself in process (MCP) is part of the outer one.
- `loop_ms` is all CPU of the loop's thread; `outside_tasks_ms` is the part no task ran: socket reads
  and TLS, HTTP parsing, database rows decoded as they arrive. `process_ms` adds the other threads.
- A request that spans two windows is counted where it ended; its CPU stays where it was used.

## Failed child attempts

A child attempt has no request line of its own, so a vendor failing only behind a route would be
invisible to anything that reads these logs. `service._audit` therefore emits one `call_child`
line for a catalog child (any `call_ref` with a step: `:rN`, `:v`, `:v2`, `:pN`, `:sN`, `:sN.M` for a
`for_each` item) whose request left for the vendor and was not refused by treg, and that got 5xx,
401, 402, 403, 418 or 429. "Left" is `CallContext.reached_provider`, set by the relay's `ON_SEND`,
except after an `httpx.PoolTimeout`: `ON_SEND` fires before httpx takes a connection-pool slot,
so a pool timeout never left. A failure before sending (an SSRF block, a failed injection or token
refresh, an exhausted local pool) is treg's own and emits nothing. A timeout after sending is the
vendor's and is logged; its `upstream_ms` is null, or only the part measured before the timeout
(the headers, when the body read timed out), so the whole wait is `duration_ms`. Successes,
misses and other 4xx emit nothing, which keeps the
volume to the failures. The line carries `org_id`, `call_ref`, `parent_ref`, `step`,
`endpoint_id`, `provider`, `credential_tier`, `status`, `upstream_ms` and `duration_ms`, all
scalars `_audit` already holds, under the same never-add list as request lines.
It adds nothing to the window counters and is not a root. Overflow children are not audited this
way and emit none.

## Window semantics

`routers.call.enter_call` (from `run_call_surface`, and before a `/tasks/` poll) registers the
arrival right after caller resolution, before
[Org admission](org-flow-control.md), so `requests` includes guard rejections and excludes
authentication time. In-flight and latency end when the root ASGI call returns or raises, after
body transmission, upstream close and awaited financial cleanup. The middleware adds no awaits,
buffering or tasks and re-raises the original exception or cancellation.

Arrivals belong to their start window; `completed`, status counts and latency to their completion
window, so `completed` is the denominator for rates and may exceed `requests`. A stream that
already sent 200 keeps status 200 and logs outcome `error` or `cancelled`; status is null when
cancelled before any response.

The summary is one reference-counted event-loop timer shared by overlapping app lifespans, with no
Redis, DB or metrics backend; it emits even when empty, can drift under loop stalls
(`window_end_unix_s` shows it) and loses the partial window on exit. It ranks the top orgs by
arrivals, keeps live requests across windows (a carried request can show zero arrivals but a peak),
and tracks a bounded number of orgs without evicting live ones. Any nonzero `overflow_*` total
means the summary is partial; request lines still name every org. `p95_ms` is the nearest-rank p95
reported as its power-of-two histogram bucket's upper bound, so it can overstate by up to 2x.

## Reading the logs

Find the orgs driving arrivals, peaks or 503s in recent `org_traffic_top` lines across all
instances, then filter `request` and the admission events by `org_id`. PIDs are only unique with
the platform's instance identity, and worker windows are not aligned. Cross-worker sums of top-N
counts are lower bounds; summed per-worker peaks are an upper bound on global concurrency. **Never
add or average p95s**: use `handler_ms` from request lines. These are handler measures, not DB
connection occupancy, provider fanout or authentication latency.
