---
title: Policy extensions - decision points a private abuse policy can plug into
status: shipped
sources:
  - src/treg/policy.py
  - src/treg/bootstrap.py
  - src/treg/application/signup.py
  - src/treg/application/call/admission.py
  - src/treg/domain/identity/promotions.py
  - src/treg/domain/catalog/sponsored.py
  - src/treg/application/call/sponsored.py
  - src/treg/application/call/first_free_call.py
  - src/treg/bootstrap_sponsored.py
  - src/treg/routers/sponsored.py
  - src/treg/routers/sponsored_forward.py
  - src/treg/application/daily_free.py
  - src/treg/application/catalog_reader.py
  - src/treg/call_variant.py
  - tests/test_policy.py
  - tests/test_call_admission.py
  - tests/test_sponsored_scope.py
  - tests/test_sponsored_call.py
  - tests/test_sponsored_service.py
  - tests/test_daily_free_catalog.py
  - tests/test_sponsored_forward.py
  - tests/test_sponsored_route_pools.py
  - tests/test_first_free_call.py
related:
  - reference/adr/0001-a-private-extension-may-grant-a-sponsored-call.md
---

# Policy extensions

Every defense mechanism is public, but the values it is tuned with need not be: a public threshold
is a target a farm script can pace under. A deployment may therefore keep its abuse policy
(thresholds, lists, scoring) in a private extension that plugs into fixed decision points.
An extension sees only what a point hands it and answers only with that point's outcomes. The
restricting points can refuse but never grant what treg would refuse, move money or change a public
limit. The sponsor points are the one granting category: the deployment pays for a call the team does
not, on endpoints it lists one by one and treg checks against its public scope rule at startup
([ADR 0001](../reference/adr/0001-a-private-extension-may-grant-a-sponsored-call.md)). Without an
extension every point takes its public default, which is the behavior the rest of these docs describe.

## Contract (`src/treg/policy.py`)

- `treg.policy` is the only treg module an extension may import; an incompatible change bumps
  `POLICY_API_VERSION`. A new point is not incompatible: it keeps the version, and an extension finds
  it by feature detection (`hasattr(registry, "on_sponsor")`), since a bump makes every deployed
  extension refuse to start.
- `create_app` loads every `treg.extensions` entry point last. A version mismatch, a failing
  `install`, or a name in `TREG_REQUIRED_EXTENSIONS` that is not installed refuses startup, so a broken
  build never serves without the policy its operator relies on.
- One handler per point; a second registration is an error.
- A slow, raising or out-of-range handler falls back to the point's public default. On a restricting
  point an extension failure is the operator's bug, not something a caller can provoke, so it must
  cost users nothing beyond treg's default. On a sponsor point the default refuses. The
  `event=policy_failed` warning gives the handler's `elapsed_ms` and timeout `budget_ms`.
  Faults roll up by `policy.<point>.<error>`, using the exception type or the label `BadOutcome`
  or `Slow`. Neither report includes the exception message, which might name a private rule.
  An extension that wants to be strict when its own state is missing decides that itself and
  answers normally.
- The budget cancels a handler at its next `await`; a handler that blocks the event loop is not
  interrupted, so handlers must not block.
- Refusals show and log only the point's public outcome, never which rule fired.
- `count_use(key, window_s)` is the one shared state an extension gets: a counter per key across every
  process, in the key-value store under its own `policy:` namespace, with a window that starts at the
  key's first use. It answers `None` when the store cannot, and the extension decides what that means;
  treg's own budgets read an unanswered count as spent. It is no decision point, so it has no default.

## `signup_credit`

Outcomes `grant` or `defer`; on failure `grant`. Asked from `signup._grant_signup_promo` before the
claim, only for a user who could claim now (`promotions.signup_promo_email`) and a grant above zero:
once per team creation, and once on the sign-in that first verifies a user who already owns a team.
The eligibility read is committed before asking, so no database connection waits on the extension.

`defer` writes nothing (no claim row, no ledger entry) and leaves the user eligible, so the point is
asked again at their next team creation; a later `grant` is the release path and needs no new ledger
entry type. A first-proof deferral is never re-asked, since a first proof happens once. The user is
told that no credit was added, never why ([money](money.md), "Signup credit eligibility").

Failure grants because the other signup-credit defenses (one credit per inbox, the human check, the
domain blocklist) still apply, so a broken extension returns to the public baseline instead of
withholding credit from every new user.

## `call_admission`

Outcomes `allow` or `deny`; on failure `allow`; budget 20 ms. Asked from `_execute_call` through
`application/call/admission.py` once a call has resolved to treg's own money (`mk.metered`: its key, or
its pay-per-use OAuth app), before anything reaches the provider on that account: the public-resource
check, the direct reserve and an overflow-only attempt all come after it. A call on the team's own
credential never asks, and a deployment without a handler reads nothing extra
(`PolicyRegistry.asks_call_admission`).

The context carries what treg already knows about the call (team, caller, key, endpoint, provider, the
catalog row's `platform`, `funding`, the raw estimate, and the call's `Origin` as `client_ip` and
`client_asn`: the address and ASN treg resolved for the request that asked for it, or for the MCP
request or the publish behind an MCP call or a hub check run) plus two facts read only for this point on the
session the call already holds: the team's first owner (the person behind every agent identity) and
whether the team bought credit it was not refunded for (a purchased block with no `revoke`). That
session is committed before asking, so no pooled connection waits on the extension, and the reserve's
own commit that follows has nothing left to send.

For a paid team, a process can reuse those two facts for up to 60 s from the start of their read
(`admission.FACTS_TTL_S`), from a bounded in-memory map; each hit saves one database query. An unpaid answer is never reused, so a purchase counts
on the next call in every process with nothing to invalidate. What may lag, by at most that minute, is a
refund's revoke (money takes the refunded credit back without waiting for this) and a change of first
owner; processes see either one at different moments. The decision is never kept: the handler is asked on every
call, and the session is committed on a hit too, since the call's earlier reads may have left a
transaction open. A failed read is not kept and fails the call. Concurrent misses each read on their
own session rather than wait on another call's while holding a connection.

The decision covers the whole call. An archive hit is refused too: it spends the team's credit on
treg's account even though no provider is reached. An overflow attempt rides the same decision, and
the context names the provider the call asked for, not the aggregator that might serve it.

`deny` is a 403 of kind `admission_denied`. Its body names the endpoint, the provider and the remedy,
never the rule: `funds_required` with the top-up URL and the own-key alternative for a team that never
bought credit, `own_key_required` with only the own-key alternative for one that did, since adding funds
could not help it. Nothing is reserved; the audit row reads `refused_by=policy`, charged 0. On MCP the
top-up URL and link are stripped like a 402's, and `hint` states the fact. A routed job skips a refused
candidate without spending its error allowance (another candidate may run on the team's own key); when
nothing ran and a candidate was refused, it answers that refusal for the routed endpoint, with `tried`,
not a 502 or a cost-ceiling 402.

Failure allows: a broken extension returns treg to its public limits (balance, caps, quotas), which still
bound the spend, instead of refusing every metered call. Failures arrive at the call rate, so the
`event=policy_failed` line is written at most once per point and error every 10 s with a `suppressed`
count; the fault event rolls up on its own. The budget cancels a handler only at an await, so a handler
deciding from memory is never cut short by a busy event loop.

## Sponsor points

Terms, one word each: a **sponsored call** is one the deployment pays for instead of the team. A **sponsored endpoint** is one a sponsored call may reach.
A **call variant** is a suffix the caller writes after an endpoint id, `<endpoint_id>:<variant>`. The
colon is reserved for it, so neither a catalog endpoint id nor a team's tool name may contain `:` (the
catalog refuses to load one, `scripts/catalog_validate.py` fails on it, and `POST /tools` and skill
registration answer 422); otherwise `x:free` could name an endpoint or a tool as well as a variant. Never say *free endpoint* or *free call* for these: `free` in the catalog is a price of zero.

An extension registers its pools and three handlers with one `on_sponsor` call, so nothing is granted
that cannot be finished:

- `pools`: `SponsorPool(id, endpoints, label, routes, sources, call_max_micro)`, one per payer: the
  deployment's own (`label` None) or a sponsor's (`label` shown as "sponsored by <label>"; `id` is
  never shown). Endpoint ids are listed one by one (no provider-wide or "all eligible" form).
  `endpoints` are sponsored however they are called, by their own id or as a routed endpoint's
  child. `routes` maps a routed endpoint to the children the pool sponsors only on a call of that
  routed endpoint: called by their own id they are not, and a child the route serves but the pool
  does not list is not asked. An endpoint or route is in at most one pool for every team and in
  source pools whose sources do not overlap; a team's own source pool pays first. `call_max_micro`
  is the most one call may hold (None: the extension decides). `sources` limits the pool to the
  teams whose first owner signed up from one of them (`User.signup_source`, which `treg login
  --github --source <slug>` sets when it creates the user); None serves every team, and a team or
  caller with no source sees only those. A pool carries no daily limit, since that can differ per
  team; the balance brings it. A bare string, a non-string id or a `call_max_micro` that is not a
  whole number of at least 0 is a `TypeError`. An empty or duplicate pool id, a blank label, an
  endpoint or route in two pools that could serve one team, a route listing no children, or an
  empty or blank source is a `ValueError` naming every problem. Either way the extension fails to
  install. `registry.sponsor_pool_for(id, source=, route=)` picks the pool that pays: on a child of
  `route`, the pool that opens that route for the child when it serves the team, else the one whose
  `endpoints` list it when that serves the team. It answers from treg's own frozen copy, so a
  catalog listing asks it for every row at no cost and the extension is never called. No pools, or
  pools that list nothing, open nothing.
- `sponsor_balance(SponsorBalanceContext) -> Mapping[pool id, PoolBalance]`, budget
  100 ms: how many sponsored calls this team has left today in each pool (`left`) of its daily
  `limit`, for the catalog to show next to the price. `routes` may hold a narrower balance for one of
  the pool's routes. The routed row takes the smaller `left` and `limit` and the later of any
  `unavailable_until` values. This optional timezone-aware datetime marks a temporary pause
  without changing either daily number. The context
  is the team facts alone (there is no endpoint yet). Asked at most once per request, never per row.
  A raise, a timeout, or anything but a mapping from registered pool ids to integer balances with
  `0 <= left <= limit` and `limit > 0`, each route balance under one of its pool's routes and valid the
  same way, gives an empty mapping: no numbers, never a refusal. A pool
  missing from a valid answer just shows none. After a raise, a timeout, or an answer that took 50 ms
  or more (`SPONSOR_BALANCE_SLOW_S`, so also an extension that turns its own timeout
  into an empty answer), the point rests 5 s (`SPONSOR_BALANCE_REST_S`) and answers empty without
  asking: a store that hangs slows one request per process in that time, not every search.
- `sponsor_total(SponsorBalanceContext) -> PoolBalance | None`, same budget: what the team has left
  today over every pool together. An extension passes `on_sponsor(total=)` only when it has such a
  limit; the pools' own balances cannot be summed into it. It shares `sponsor_balance`'s rest after a
  failure, since both read one store.
- `sponsor_admission(CallAdmissionContext) -> SponsorGrant | SponsorRefusal`, budget 250 ms (it may count in
  a store of its own several times). With no handler, the 400 `SPONSOR_NOT_OFFERED`. A raise, a timeout
  or anything but a grant or a well-formed refusal (status 400, 403, 429 or 503, a non-empty message,
  optional non-negative integer `retry_after_s` and optional nonblank string `reason`) is the 503
  `SPONSOR_UNAVAILABLE`: unlike the restricting points
  it fails closed, because the failure would otherwise spend the deployment's money without the limits
  the extension exists to apply. A refusal's message reaches the caller as written. 403 is for a team
  that cannot get a sponsored call at all until it changes something (a payment, say): not a limit
  that resets (429) and not an outage (503), so it carries no `retry_after_s`.
- `sponsor_finish(CallAdmissionContext, SponsorGrant, SponsorOutcome[, *, cost_micro=...])`, budget
  250 ms: exactly once for every grant, on every path, with `served` when a paid call with that
  result would have been charged and `failed` otherwise. When the registered handler accepts a
  `cost_micro` keyword argument (checked once at `on_sponsor`), treg also passes the call's raw
  settled cost in the units of `ctx.estimate_micro` (before margin): the provider-reported cost or
  listed price when billable, or `0` when unbilled or before settlement, including when a call is
  cancelled after settling so budget counters reflect actual spend while the caller's count is
  refunded. Older 3-argument handlers keep working unchanged. The grant's `handle` comes back
  unchanged, so an extension gives back what it took.
  It runs to its budget even when the caller is cancelled; a failure is reported and dropped. The
  sponsored service's shutdown waits for it (`policy.drain_sponsor_finishes`), including a finish a
  call cancelled by the shutdown starts after its own cleanup, for at most about twice the budget, so
  a deploy does not lose the grants of the calls it cuts off. A refusal,
  or an admission cut off by its budget, is never finished: the extension undoes what it took itself.

Both sponsor points get the same `CallAdmissionContext` as `call_admission`, with `funding` set to
`sponsored`, the client's IP address and ASN, `sponsor_pool` (the pool `sponsor_pool_for` picked,
which the extension counts against) and `route_id` (the routed endpoint on a child of one) filled in,
so a rule written for one runs on the other.
When one rule serves several points, `funding` says which path it is on: `platform` and `billed_oauth`
are paid by the team, `sponsored` by the deployment or a sponsor. A rule meant for every call the
deployment's credentials make must not test `funding == "platform"`. Freshness differs by path. On the
paid path, a team that has not paid is read on every call, so a top-up counts on the next call. On the
sponsored path the team facts may be up to a minute old, so for up to a minute after a top-up a
sponsored call still sees `org_has_paid` false. A sponsored call is never asked `call_admission`: a
rule that must hold on both runs in `sponsor_admission` too.

**Scope** (`domain/catalog/sponsored.py`). An endpoint can be opened only when treg's own rule admits
it: synchronous, not routed, not priced at $0 (`:free` serves that without a pool, "Forwarding"), and of
a provider without a trial pool. Its price may depend on the
request or the answer, so the price of one call is not bounded by this rule: `estimate_micro` is what
a paid call of the same request would hold (`MarketplaceCall.held_micro`: a price per row times the
rows asked for, never below the row's declared worst case), and an extension that opens such an
endpoint must refuse a request whose estimate is more than it will pay for one call. The settled cost
can be lower, or above it when the provider charges more than the hold covers: that is logged
(`event=sponsored_charged_above_price`), and `sponsor_finish` gets the real figure as `cost_micro`.
A sponsored call must also be able to reach it (`call.sponsored.unservable`): its method is one the sponsored service routes (`METHODS`, GET and
POST), and the catalog lets the call path serve it on treg's own key
(`call.resolve.sponsored_refusal`): no authorization method of the team's own (OAuth), a provider
with a pasted key rather than a user's account, and `platform_eligible` (priced, not the team's own
account, not blocked on treg's plan).
`create_app` checks every pool's endpoints and routes right after loading extensions
(`bootstrap.check_sponsored_endpoints`) and refuses to start when any listed id, a route's children
included, is unknown, out of scope, unservable or on a trial pool, when a route is not a routed
endpoint, or when it lists a child it does not route to, naming each with its reason: a wrong list stops a deploy
instead of leaving an endpoint silently closed. A listed endpoint whose provider has no platform key
here (`platform_key_for`, a setting) is a deployment fact rather than a wrong list, so it does not
stop either service: each logs one error line at startup, `event=sponsored_endpoints_closed
reason=no_platform_key`, naming every such endpoint and its provider, and closes them in the
registry's pools (`PolicyRegistry.close_sponsored_endpoints`; a route keeps its place with no child,
so the extension's balance for it stays valid) for the life of the process. Every
reader of the pools then sees them as not sponsored: no mark or `:free` line in discovery, for them
or for a routed row over them, and `:free` is the sponsored service's 400 `sponsored_not_offered` with an `sf1_` call
id. Settings change only with a restart, so deciding this once is enough; with every listed
endpoint closed, both still start. An account of treg's that runs out later is a call-time 503. The catalog is parsed once per process from the files shipped with treg,
so pools that passed at startup cannot go stale before the next start.

**The call path** (`application/call/sponsored.py`). A sponsored call is a `CallInput` with
`sponsored` set to a `SponsoredCall`: the team facts the sponsor points need (owner email, whether the
team has paid), the team's source (its first owner's `signup_source`), the caller's deny rules and the
team's capability pins, read by `read_sponsored_call` and kept by the entry point
that serves sponsored calls for up to a minute, so a cached caller reaches the upstream without a team
read. `routers/call.run_sponsored_call` runs one. It goes through `execute_call` with these
differences, and the paid path is untouched:

- Refused with 400 before anything else when no sponsor is registered (`sponsored_not_offered`, the
  `SPONSOR_NOT_OFFERED` message), when no pool pays for the endpoint for this team
  (`sponsor_pool_for`, so a child a pool lists only under a route is refused when called by its own
  id) and it is not a routed one with a sponsored child the team's pins allow (`sponsored_not_offered`), or when the call acts for an end user or carries tags
  (`sponsored_unsupported`, the reason from `call.sponsored.unsupported`, which the
  catalog shares). Every message names the paid call: the same id without the variant.
- Resolution goes straight to the platform tier: no tool or secret read and no overflow aggregator. Only
  a keyless row priced at $0 is served with no key. The team's capability pins apply from the `SponsoredCall`, with the same 403
  `capability_pinned`; when a pool pays for the pinned endpoint for this team, the refusal says to call it with
  `:free`. The capacity state and lock apply as on a paid call; an
  endpoint with no platform key to serve it answers 503 `sponsored_unavailable`.
- Authorization keeps the path check, the member's tool permissions and the deny rules from the
  `SponsoredCall`; it skips the member daily cap and `call_admission`.
- A pool with `call_max_micro` covers no request that would hold more: treg answers it with 400
  `sponsored_over_cap` (the estimate, the cap and `paid_retry.endpoint_id`) before asking `sponsor_admission`.
- `sponsor_admission` is asked where a paid call would reserve. A refusal answers with its status,
  message and `Retry-After` (`sponsored_refused`, or `sponsored_unavailable` for a 503). The optional
  machine label `SponsorRefusal.reason` travels through `CallFailure.sponsor_reason` to internal
  telemetry only. It never enters a response header, body or public failure kind.
  A 429 may include `SponsorRefusal.scope` as `detail.limit_scope` (`concurrency`, `endpoint` or
  `team`). Unknown scopes and scopes on other statuses are ignored. Only `endpoint` and `team`
  add `paid_retry` to a 429. The retry names the endpoint the caller chose, including on a route.
  A grant runs
  the call holdless on treg's key: no hold, no spend cap, no `CallRecord`, no idempotency record,
  archive off. The response reports a cost of 0. The settle still decides what a paid call would have
  been charged, and `sponsor_finish` gets `served` when that is above 0 and the call was not
  cancelled (no caller gets a cancelled call's answer), else `failed`; it runs in `execute_call`'s
  `finally`, so success, an upstream error, a timeout, an exception and cancellation all finish the
  grant once.
- A deadline (`sponsored.deadline_s`, `TREG_CALL_TIMEOUT_S` plus 5 s) bounds the call from before its
  admission to its answer. An upstream that keeps the call open, or a re-send on its `retry-after`,
  would otherwise outlast the forward that brought it. On the deadline the call is cancelled, the
  grant finishes `failed`, and the answer is the 504 `sponsored_timeout` with `Retry-After: 5`.
  Nothing else can stretch a call: it uses one of treg's accounts, picked before the relay, and never
  fails over to another.
- A routed endpoint (`treg.<job>:free`) routes only among `sponsored.routed_children`: its children a
  pool pays for this team as children of this route and those priced at $0, less those the team's pins
  refuse, each on treg's key or keyless (no own key or tool, no team read). Each child carries the route
  (`SponsoredCall.route`), so the pool that opens the route pays for it. Each child a pool pays for is a sponsored call of its own: admitted, counted, finished and
  evented like a direct one, with no deferred settle, and the parent takes no allowance and writes
  no record. There is no cost ceiling, so `X-Treg-Route-Max-Cost` is ignored; `X-Treg-Route-Verify`
  and `X-Treg-Route-Upgrade`, which ask an endpoint outside the plan, are a 422
  `route_sponsored_unsupported`. A refusal skips one child. Only a `team` limit skips all remaining
  sponsored children. A child priced at $0 is not counted, but on a route
  with children a pool pays for it is asked only while `sponsor_balance` shows calls left for the team on
  that route, or shows no numbers. When every child was skipped, the route returns the first
  `team` refusal, else the first `endpoint` refusal, else the first refusal, with its `Retry-After`.
  An answer already in hand is kept. A miss with a refusal carries
  `X-Treg-Route-Stopped: free_call_limit` and the same choice of refusal's `message`, `retry_after_s`
  and `limit_scope` in `_treg` when present. Only a 429 with `endpoint`, `team` or a legacy
  unspecified scope offers `paid_retry` on that miss. A `concurrency` refusal takes precedence over a
  later `call_max_micro` stop on a miss so a busy free provider still asks the caller to wait rather
  than pay. A child dearer than its pool's
  `call_max_micro` otherwise ends the walk, in the route's own order: when a provider asked before it
  answered a miss, the call is that miss with `stopped_before`, `paid_retry` (the routed endpoint and
  an `X-Treg-Route-Exclude` naming the providers asked) and `message` in `_treg`, and
  `X-Treg-Route-Stopped: free_call_max`. The cap gives a 400 `sponsored_over_cap` only when every
  attempt was skipped. An earlier provider error with no answer keeps the 502 `route_failed` and
  its `tried` list.
- The call id is `sf1_` and 32 hex digits (`ids.new_sponsored_call_id`). Nothing is kept under it, so
  `/reviews`, `/marks` and the MCP `review` and `mark` tools refuse an `sf1_` id with a 400 that says
  so, before any database read. `/feedback` accepts one in `call_ids` and keeps it unverified, without
  looking it up. The call event is written as for any call, with `funding`
  `sponsored`, `key_slot`, `sponsor_pool` and, on a routed child, `route_id` in its `input_meta`.
  A stopped root call records `free_stop` (the route stop or sponsor refusal code) and, when
  present, the public `free_limit_scope`.

**The first free call** (`application/call/first_free_call.py`). The one thing a sponsored call leaves on
its team is `Org.first_free_call_at`, so a team that has only made free calls is not read as one that
never called. `sponsored.finish` notes it on a 2xx or 3xx answer: of a direct call when its grant
finishes `served`, of a routed call when its own `X-Treg-Route-Outcome` is `hit` or `weak`, whichever
child gave it. (`<id>:free` of a row priced at $0 is an ordinary recorded call on the main service, so
it sets `Org.first_call_at`.) A refusal, an upstream failure, a timeout, a cancelled call, a routed miss and a
`per_success` miss note nothing. Every sponsored call has a team: a caller `require_member` refuses never reaches it.
The write is one conditional `UPDATE` in a task of its own, after the upstream has answered: the answer never
waits for it, and it runs one at a time (`MAX_WRITES`) for up to `WRITE_TIMEOUT_S` on the `background`
pool, so a write waiting on a locked team row takes no connection a call needs. A team
already marked is known from the kept caller, and one just asked about is not asked again for
`ASK_AGAIN_S`, so a failed or skipped write is made up by a later free call. `Org.first_call_at` is
untouched: it stays the first call on the paid path, which the ads conversion reports
([ads-conversions](ads-conversions.md)). `GET /orgs/{id}/first-call` answers for either.

**The sponsored service** (`bootstrap_sponsored.create_sponsored_app`, `routers/sponsored.py`).
Sponsored calls are served by a separate process built from the same code, so they never take a paid
call's workers or connections. It serves `/call/{rest}` (GET and POST) and `/healthz`, nothing else,
loads the same extensions and runs the same startup check. The main service forwards a sponsored
call to it with the variant already stripped from the endpoint id ("Forwarding", below). Running it:
[deploy](../ops/deploy.md) ("The sponsored service").

- **Trust.** A request must carry `X-Treg-Sponsored-Forward` equal to `TREG_SPONSORED_FORWARD_TOKEN`,
  compared in constant time; anything else is a 403 before any read, with `X-Treg-Error-Code:
  sponsored_misconfigured` so the main service can tell it from a refusal of the caller, and the
  service refuses to start with the setting empty. Only then are `X-Treg-Client-Ip` and `X-Treg-Client-Asn` read, as the main
  service saw the client; a malformed value is unknown (""). The relay drops every `X-Treg-*` header,
  so none of them reaches the upstream.
- **Callers.** On a miss the service runs `require_member` unchanged, then `read_sponsored_call`, and
  keeps both 60 s from that read, keyed by a hash of the credential (token, team header and session
  cookie). A live identity token with an expiry is keyed on its claims without the expiry, so each
  call of one MCP OAuth connection, which mints a new short-lived token per tool call, is one caller;
  an expired one never verifies, so it never reaches the store. The read has 1 s, waiting for a turn included; a slow or failed one (a database that refuses
  connections, logged once with its type) is the 503 `sponsored_unavailable`. A refusal is kept 5 s: a key created just after a refused attempt works
  within seconds, and the same bad key in a loop costs one read per 5 s. Misses for one credential
  share one read, and at most 4 reads run at once per process, so a flood of distinct bad keys holds
  at most 4 connections. Both stores are bounded, and refusals never push a caller out.
- **What the minute costs.** A suspension, a revoked key, a new deny rule or pin, or a change to a
  member's tool access reaches sponsored calls up to 60 s late, and `org_has_paid` lags a top-up as much.
- **No record.** No exit writes a call record, but every failed exit logs one `call_error` line with
  its `sf1_` call id, as a paid call does, so a failing sponsored service alerts like the main one
  (`request.state.call_unrecorded` skips only the record). A refusal before the call (no forward, a
  bad key, an unknown route) still carries `X-Treg-Error` and an `sf1_` call id. An exception treg
  did not expect is logged with its traceback and answers the 500 `unexpected_exception` in treg's
  error shape, with its call id, rather than a bare 500.
- **Shared state.** Of the shared key-value store a sponsored call reads only the published route
  rules and the team's published flow-control snapshot, both from per-process copies refreshed in the
  background or every few seconds, never from the database. Of that snapshot only an operator's pause
  applies, as on a paid call: the 429 `org_traffic_paused` with `Retry-After`, before the sponsor is
  asked. Its concurrency and rate limits do not: the extension counts sponsored calls in its own
  store. The operator's org/endpoint allowance and the account capacity state and lock apply as on
  a paid call.

**Forwarding** (`routers/sponsored_forward.py`, `call_variant.py`). The main service reads the call
variant on the raw `/call/` path in a middleware that runs before routing, so a sponsored call costs
it no authentication, team, money or archive read and holds none of its database connections. A path
with no colon or `%3` takes the paid path with no other work.

- **Where a variant is.** Only the endpoint-id form takes one: a single path segment, with no `/`
  or `%2F`. `:`, `%3A` and `%3a` all separate it, and the variant itself is matched exactly against
  `call_variant.VARIANTS` (`free`, and the route variants `pro` and `flash`), so `:FREE` or
  `%3A%66ree` is refused rather than served. An
  edge rule that matches `:free` and `%3Afree` on a normalized URL therefore sees every sponsored
  call. A colon in a vendor path (`models/x:generateContent`) or a URL is the upstream's and is never
  read. Another variant, more than one, or an empty one is the 400 `unknown_call_variant`, naming the
  supported variants, before any lookup. A team tool cannot shadow `<id>:free`: a tool name cannot
  contain `:`, and the forward runs before tool resolution.
- **Priced at $0 stays.** `:free` on an endpoint the catalog already prices at $0, or a routed one with
  such children, is not forwarded unless a pool opens it (`daily_free.as_route`): it runs on the paid path as
  `X-Treg-Route: free` ([route-rules](route-rules.md), "Free only"), so no sponsor is asked, no daily free
  call is counted, and it works on a deployment with no sponsor. It is an ordinary recorded call. A routed
  endpoint with both kinds of children is forwarded and asks both; those priced at $0 are served keyless
  or on treg's key, and neither asked of the sponsor nor counted.
- **Route variants stay.** `:pro` and `:flash` are not forwarded: the middleware passes the
  request on to the paid route as `/call/<endpoint_id>` with `X-Treg-Route: <variant>`, the header a
  caller may also send itself ([route-rules](route-rules.md), "Route variants"). A request that also
  sends a different `X-Treg-Route` is the 400 `route_variant_conflict`. The MCP `call` tool does the
  same in process; the CLI writes the variant into the path, so it needs nothing of its own.
- **The prefix is literal.** The variant is read only after a raw path that starts with `/call/`.
  The router decodes the path, so `/%63all/x:free` or `/call%2Fx:free` would reach the paid route
  with `x:free` as its endpoint id. Such a path, with a `:` or `%3A` anywhere, is the 400
  `unrecognized_call_path`. Without one it is the paid call it always was, and an encoded character
  after a literal `/call/` (a `%2F` in a vendor path) changes nothing.
- **Where it goes.** Unless this deployment forwards (`daily_free.forwards`: an extension registered
  a sponsor, and `TREG_SPONSORED_FORWARD_URL` is set), `:free` is the 400 `sponsored_not_offered`
  (the `SPONSOR_NOT_OFFERED` message), with no call id. Unsetting the URL is how an operator turns
  daily free off; the catalog then offers none either (below). Whether a pool opens the endpoint is
  the sponsored service's to decide, so with no pool yet `:free` still reaches it and comes back as
  its 400 `sponsored_not_offered` with an `sf1_` call id, which proves the forward works before
  anything is offered. Otherwise the request goes to
  `<url>/call/<endpoint_id>` with its method, query string, body and headers as received; an
  octet of the path or query outside printable ASCII is percent-encoded, so the same octets
  arrive (`_ascii`). Dropped:
  hop-by-hop headers, any client-sent `X-Treg-Sponsored-Forward`, `X-Treg-Client-Ip` or
  `X-Treg-Client-Asn`, and the edge's own address and ASN headers (`client_ip.edge_headers`), which
  the sponsored service, configured without them, would otherwise relay to the vendor. Added: the forward secret, the client address as `client_ip.of` resolves it,
  and the ASN from the header `TREG_CLIENT_ASN_HEADER` names (digits only, else empty, and empty when
  the setting is). Neither service honors an `X-Treg-Free` header, and a paid call never carries the
  three forward headers past the relay. An MCP `call` reaches the same forward (`sponsored_forward.forward`)
  with the MCP request's own address and ASN as its `Origin`: its `headers` argument cannot set
  either, nor the forward headers (`mcp_calls`).
- **The answer** is streamed back as sent: status, headers (less hop-by-hop, `date`, `server`
  and the internal `X-Treg-Sponsored-Outcome`)
  and the raw body bytes, so `X-Treg-Call-Id`, `X-Treg-Cost-Micro`, `X-Treg-Error*` and
  `Retry-After` reach the caller unchanged. Each process has one forward client. It waits 3 s to
  connect and, for an answer, 10 s past the sponsored call's deadline, so a sponsored call always
  answers first. A failed forward carries `Retry-After: 5`, and what it suggests depends on whether
  the call may have run. When the service could not be reached (no connection, or none free in 2 s),
  nothing ran: the 503 `sponsored_unavailable` with the `SPONSOR_UNAVAILABLE` message. When the forward was sent, then timed out or broke, the call may still be running and
  counted: the 503 `sponsored_interrupted` says to try again shortly, never to pay for it. So does a
  server error that carries no call id: every answer of a call has one, so it is the server's own (a
  call its shutdown cancelled, a crash). An answer with `X-Treg-Error-Code: sponsored_misconfigured`
  is the far end refusing the forward itself (a wrong secret, or a URL that points at a main
  service): nothing ran, so it becomes the 503 `sponsored_misconfigured`, which offers the paid call
  and is logged as `event=sponsored_forward_misconfigured`. None of the main service's own refusals
  here writes a call record or carries a call id. HTTP records these exits as `call_error` without
  resolving a caller. MCP records them as `mcp_call_refused`.
- **Internal attribution.** After verifying the forward, the sponsored service signals database
  saturation, provider contact or a resolved, unpinned capacity refusal before contact, along
  with settlement finalization when known, in `X-Treg-Sponsored-Outcome`.
  `answer_headers` discards upstream copies first. Both main-service adapters remove the header.
  `mcp_calls._sponsored` uses only this signal to populate the corresponding call outcome.
- **No second hop.** Only a main service sends the forward secret, so a `/call/` request that
  carries it (compared in constant time) reached a main service through a forward URL that points
  at one. The main service refuses it before anything else, the 403 `sponsored_misconfigured`, rather
  than forward it again or serve it as the paid call its stripped variant would make it.
- **MCP.** The `/mcp/` `call` tool splits the variant off `endpoint_id` before the catalog lookup and
  method inference (an unknown one gets the same message), and calls `/call/<id>:free` in process, so
  this one forward serves both; it passes on the caller's address and ASN as it does for per-IP
  limits. Its team lookup (`_resolve_org`) still reads on the main service.

**In the catalog** (`application/daily_free.py`). Search, `catalog get` and a platform's answer
(`/catalog/platforms/{slug}`) mark each sponsored endpoint so an agent learns to write `:free` where
it picks a tool. The dashboard's comparison page shows a job's auto-route row from that answer: the
starting price struck through for Free, the calls left today, the `:free` line to copy, and a note
that a provider called directly is billed at its price. `/meta`'s `daily_free` says only that some
pool serves every team, and the dashboard then names free calls beside the balance and in the welcome
dialog. Beside the balance it counts them from `GET /catalog/daily-free` (`daily_free.total`:
`{left, limit}`, `unavailable_until` during a pause, nulls without a number), read on load, on
opening the balance, on returning to the tab and, in a visible tab, at a random moment of the minute
after a refill, so open dashboards do not all ask at once. No call response or CLI balance shows them. A routed row is marked like one when a
sponsored child the caller may call sits under it (`daily_free.pools_of`), so an agent that picks the
routed row, as it usually does, finds `:free` there; its numbers are its children's pools' summed
(`daily_free.terms`, a pool's narrower route balance counting on its route's row, and its `endpoint_limit`
on the row of each endpoint it lists), with
`sponsored_by` only when one sponsor pays for them all. A child a pool lists only under a route is
not marked on its own row. What is marked depends on the team's source: a caller not known, or a
team with none, sees only the pools that serve every team, and a `free` page built without the team
(the team MCP's fallback below) lists only those.

- **The facts.** A sponsored row, and `catalog get`'s `endpoint`, carry `daily_free`: `left` and
  `limit` from the balance (null when there are none), and `sponsored_by`, the pool's label (null for
  the deployment's own). When all balances are known and every pool with calls left is paused,
  `unavailable_until` gives the earliest reset in UTC (`YYYY-MM-DDTHH:MM:SSZ`). An exhausted
  row has no such field. `catalog get` and a platform's answer add a `<id>:free` template
  unless paused or exhausted. The endpoint's own `call_template`
  stays the paid line for a plain lookup. A lookup of `<id>:free` returns the same catalog detail
  and selects the sponsored template while available. During a pause, explicit `<id>:free`
  lookups omit the template. An unoffered variant gets the plain template
  and a hint about the listed price. Without `daily_free.offered`, `free` lists nothing. Numbers make
  the answer `Cache-Control: private, no-store`.
- **One balance per answer.** `daily_free.offers` reads the caller when the answer lists a row a
  sponsored call may name, and asks `sponsor_balance` only when it offers one to a known team, once, after the route is done with its
  own session. The team facts come from the sponsored service's caller store (`sponsored.remembered`), so a
  credential seen in the last minute costs no read; a miss costs its one `require_member` and
  `read_sponsored_call`, and a refused, slow or failed read (a database that refuses connections,
  a full pool) shows no numbers; a failed one logs `event=sponsored_caller_unread` with its type. A failed or slow balance costs
  at most its 100 ms, then rests (above), and shows no numbers.
- **Nothing for a request that cannot use it.** `daily_free.unsupported` says why a request can
  never make a sponsored call here: the deployment does not offer them (`offered`), or
  `call.sponsored.unsupported`, the call's own rules, refuses whatever it names
  (`X-Treg-End-User`, `X-Treg-Meta` or a key's pinned tags). Such a request is offered
  nothing: no marks, no `daily_free`, a paid call line, and no balance
  asked. Its headers decide before any read; the team and key are judged from the caller `offers`
  already reads. A `free` search answers an empty page with `daily_free_unsupported`, the reason.
  The answer is `Cache-Control: private, no-store`.
- **Nothing the team's pins or source rule out.** A pool limited to other sources is not offered, as
  if it did not exist. A sponsored endpoint whose capability the team pinned to
  another provider (`call.resolve.pinned_away`, the rule a call is refused by) is not offered:
  no mark, no `:free` call line or `call_template`, none on a routed row over only such providers,
  and no row on a `free` page: there the offers are asked over every row a sponsored call may name
  (`daily_free.pooled_ids`) before the page, and the ranker keeps only those offered, so the
  ranking, `total` and the `limit` cut all leave it out. The pins come with the caller `offers`
  reads (`SponsoredCall.pins`), no read of their own, so a new pin reaches discovery when that
  caller is next read, as it reaches `:free`. The team MCP takes the offers from its access lookup; when that lookup does not answer, it marks every sponsored row as before,
  with no numbers. Its `free=true` page is the answer `GET /catalog/search?free=1` gives
  (`routers.catalog.search_answer`), read as the connection's team, so the pins are applied in that
  one place; the page's offers come with it and its access lookup then asks for the access alone
  (`daily_free: false`), so the balance is still asked once. When that search does not answer, the
  page is built from the store without the pins.
- **Who reads.** The catalog's answers take who reads as a typed `CatalogReader`
  (`application/catalog_reader.py`): its credential, team, whether it reads as one end user, and
  whether it sends caller tags. An HTTP route builds it from the request it received
  (`CatalogReader.of_headers`); MCP builds it from the member its bearer proves and the connection's
  own `X-Treg-Meta` and `X-Treg-End-User`, so no tool argument names the reader.
- **The filter.** `free` on `GET /catalog/search` and on the team MCP `catalog_search`
  (`treg catalog search --free` in the binary CLI) is `application.catalog_search.free_page`: the
  ranker scores the rows a sponsored call may name only, routed ones included, before any cut, so a narrow filter never starves the page;
  with no words it lists every one. It runs no judge and writes no experiment record, like the
  recently-added options, which it narrows when both are given. The answer says `daily_free_only`.
  Ranking without the filter is unchanged.
- **The text.** Server views ([cli-binary](../interface/cli-binary.md)) print a sponsored row's price
  as `221/300 daily free left (sponsored by X), then $0.002/call`, or `daily free, then ...` without
  numbers, the price formatted as everywhere else, and end the page with a `daily_free` line on how
  to use `:free`. Search rows keep `0/N` once used up.
  `catalog get` prints a `daily_free` line (`221/300 daily free left`, the price once used up), its
  `call` line on `<id>:free`, and an `access` line ending "calls with :free are not charged". At
  `left == 0` the `daily_free` line says none are available right now (try `:free` again later, or
  call without it), naming no time (the call's own 429 says when), and `call` and `access` are the
  paid ones. The team MCP says the same in `daily_free` on rows and on `catalog_get`,
  `daily_free_note`, and `call_template`s on `"<id>:free"` while available. Paused rows show the
  daily balance and UTC reset. Search templates keep the plain id for `own_key`, and a `free=true`
  page drops templates on paused and used-up rows. Search takes the
  numbers from the `/catalog/endpoints/access` lookup it already makes, which also says
  `daily_free_unsupported`; the connection's `X-Treg-Meta` goes with that lookup and with
  `catalog_get`'s. The connection's instructions never mention daily free; only an agent shown a
  marked row learns of `:free`. The Python CLI builds the same text with these builders, so a
  release older than them shows the field only under `--json`.
