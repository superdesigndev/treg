---
title: Provider capacity - knowing what treg's own vendor accounts have left
status: shipped
sources:
  - src/treg/domain/capacity/__init__.py
  - src/treg/capacity_notice.py
  - tests/test_capacity_notice.py
  - src/treg/domain/capacity/collectors.py
  - src/treg/domain/capacity/policy.py
  - src/treg/domain/capacity/sweep.py
  - src/treg/domain/capacity/view.py
  - src/treg/domain/capacity/routes.py
  - src/treg/domain/capacity/signatures.py
  - src/treg/domain/capacity/verify.py
  - src/treg/domain/capacity/marks.py
  - src/treg/domain/capacity/events.py
  - tests/test_capacity_protect.py
  - src/treg/infra/upstream/limiter.py
  - src/treg/infra/upstream/inflight.py
  - tests/test_upstream_inflight.py
  - src/treg/domain/capacity/overflow_spend.py
  - src/treg/domain/capacity/routes_view.py
  - src/treg/application/call/overflow.py
  - src/treg/application/call/overflow_budget.py
  - src/treg/alembic/versions/0007_overflow_spend.py
  - tests/test_capacity_overflow.py
  - tests/test_capacity_overflow_spend.py
  - src/treg/alembic/versions/0008_org_platform_overflow_disabled.py
  - tests/test_capacity_smoothing.py
  - src/treg/domain/capacity/fair_share.py
  - tests/test_capacity_fair_share.py
  - tests/test_place_before_money.py
  - src/treg/infra/provider_concurrency.py
  - tests/test_provider_concurrency_redis.py
  - src/treg/domain/capacity/rate_observe.py
  - src/treg/infra/provider_rate.py
  - tests/test_capacity_rate_observe.py
  - src/treg/domain/capacity/overflow_seed.json
  - src/treg/infra/upstream/aggregators/__init__.py
  - src/treg/infra/upstream/aggregators/orthogonal.py
  - src/treg/infra/upstream/aggregators/monid.py
  - src/treg/infra/upstream/aggregators/catalogs.py
  - src/treg/alembic/versions/0006_overflow_route.py
  - tests/test_capacity_overflow_routes.py
  - tests/test_influencersclub_overflow.py
  - scripts/contactout_overflow_verify.py
  - src/treg/worker.py
  - scripts/provider_balances.py
  - src/treg/alembic/versions/0005_capacity_policy_snapshot.py
  - tests/test_capacity_know.py
  - tests/test_capacity_collectors.py
related:
  - architecture/data-model.md
  - architecture/money.md
  - architecture/proxy-model.md
  - ops/deploy.md
---

# Provider capacity

When a treg-owned vendor account runs dry, callers receive an upstream refusal they cannot fix
themselves. Capacity handling has three layers: **know** the runway, **fund** before it dies, and
**protect** the call when it dies anyway (refusal before reserve, same-endpoint overflow, a typed
503). Live account state and production observations belong in the private provider-capacity
runbook in `treg-internal`.

Scope: treg-owned platform credentials only. A caller's own tool or key is never consulted or
affected by anything here (non-negotiable 1). A `platform_auth: anonymous` catalog fallback is not
the platform tier either: the shared-key spacer and capacity marks do not apply to it, and an
anonymous upstream 429 is relayed without marking treg's account. Removing the provider from
`TREG_PLATFORM_PROVIDERS` stops both the anonymous and the platform-key offers while team keys keep
working.

A provider can have several treg-owned accounts (`TREG_PLATFORM_ACCOUNTS`,
`architecture/proxy-model.md`). Smoothing buckets, fair-share places, call-path locks, policies,
snapshots and sweep readings are per account (a further account's keys are suffixed `#<label>`,
e.g. `apollo#b`), and the provider is out only when every account is. An account the sweep reads
empty gets no calls while another can serve, so no caller is spent probing it; the next sweep that
reads it refilled returns it to rotation. A reading below the provider's `_DRAIN_BELOW` mark (in
its own unit) is `low`: the account still serves, but calls go to the provider's other accounts
while any is not low, so an account leaves the rotation before it runs dry. Size a mark to outlast
the gap between two sweeps at the provider's busiest burn. With every account out, a call is
refused or probes the first account serving the endpoint (the primary, unless the row names
its account; see [proxy model](../architecture/proxy-model.md)).

Provider-specific facts (meter quirks, rate sources, exhaustion bodies) live on the provider's
collector, its `_KNOWN` / `_RATE_LIMITS` entry, its signature row or its catalog file, not here.

## Know

- **Every platform-key slot has a balance decision**: it is on `BALANCE_ROUTES` (a free collector
  reads its balance) or on `NO_BALANCE_API` (with the reason none exists), under the slot's
  spelling; `test_every_platform_key_has_a_balance_decision` fails a new slot that is on neither.
  A collector never spends a paid call to read a balance.
- **What a collector reports.** A sweep reading below `EMPTY_BELOW` refuses the provider's
  shared-key calls, so a collector reports a meter that bills overage rather than refusing as
  informational once spent, and sums every pool that can pay for a call. Vendors in
  `OVERDRAFT_SERVED` keep serving past zero, so their low balance is informational and `overdrawn`;
  each needs a refusal signature. A meter of several independent pools that cannot be one scalar
  is an informational observation that never marks the provider exhausted.
- **`collectors.py`** returns `{value, unit, note}` and is shared with `scripts/provider_balances.py`.
  `provider_balance()` never raises (a failure is a row) and reads the key *setting*, not
  `platform_key_for`: the serving allow-list is a kill switch, and a provider just switched off is
  exactly one whose last balance we still want. A further account (`apollo#b`) is read with its own
  credentials only (`account_credential`), the second half of a pair included: a collector that
  needs another setting takes it through `cred`, never from Settings.
- **`policy.py`** - `CapacityPolicy` defaults per account (`_KNOWN`). The population is every
  `platform_key_*` slot, each further account of one, plus `overflow:orthogonal` /
  `overflow:monid` (aggregators are prepaid accounts too). `ensure_policies` inserts missing rows only (a hand-edited row is never
  overwritten; a stored `rate_limit` still equal to a default listed in `_PREVIOUS_RATE_LIMITS`
  was seeded, not edited, and moves to the current default) and returns the providers still `unknown`, which a person must classify; code never
  guesses. A further account's row takes its provider's classification. `latest_state()` is the
  pure rule: no, failed or old (`STALE_AFTER`) observation is `stale` and never refuses a call;
  `remaining < EMPTY_BELOW` on an exact observation (a spent float pool can read a few millionths,
  never zero) is `exhausted` until `resets_at` or the next sweep; below `_DRAIN_BELOW` it is `low`.
- **`sweep.py`** - `run_sweep(db)` collects every account in parallel with the DB idle, writes one
  `CapacitySnapshot` per account, publishes each `LatestState` to ratestore as
  `capacity:state:<account>` and commits once; `--only apollo` also sweeps `apollo#b`. The key is the Settings slot spelling
  (`fiber_ai`); `state_key()` maps a catalog id (`fiber-ai`) onto it, so readers find the state
  under either spelling. A note that looks like a credential is withheld before it is stored. A
  failed HTTP balance route is stored as its status code only (`_failure_note`: httpx messages
  carry the request URL, and some routes take the key in the query), and an error text holding
  the provider's credential value or a query credential mark is withheld (`snapshot_from`). The
  sweep never touches the call path's locks: the meter it reads may not be the allowance that ran
  out.
- **`view.py`** - `LatestStateView`, the in-process copy of both namespaces reloaded from ratestore
  on a TTL by an explicit `await load()`; its readers are sync and I/O-free so `resolve` can call
  them. A writer calls `invalidate()`; other replicas see the change within one TTL.

`treg-worker capacity sweep [--only a,b] [--json]` runs it. It is deliberately not a `treg`
subcommand: the light CLI may not import the DB stack, and the sweep needs the platform keys plus
outbound third-party calls, which are worker work and never dataplane lifespan work.

`CapacityPolicy` and `CapacitySnapshot` are written by the worker only. `usd_per_unit_micro` NULL
means never invent a dollar figure. Numbers only, no key or payment detail.
`treg.domain.capacity` may not import outer layers (import-linter contract), and money is never
touched: capacity marks are ratestore rows, never balances.

## Protect: refuse before reserve

The call path reads the view and runs the breaker (`marks.py`, namespace `capacity:lock:<key>`;
key = provider for a balance signature, endpoint id for a quota one). The mechanics and the typed
`provider_capacity` 503 are in `architecture/proxy-model.md` § Platform capacity and
`interface/api.md`. In one line: locked provider or endpoint means a 503 before any hold, with
alternatives named and one probe a minute excepted; two signatures on treg's key within the strike
window, a minimum gap apart with no 2xx between, lock it; the probe's 2xx opens it, whether the
lock or the sweep's reading refused it.

The breaker is deliberately slow to open and quick to close: a false lock costs every caller a 503
(or the aggregator's price) for as long as it lasts, while a missed one costs one relayed vendor
error. A vendor with auto top-up hovering near zero answers a genuine quota 429 once in thousands
of calls; one strike must not take the provider away from everyone.

- The sweep's `exhausted` reading gets the same probe, from one minute after the reading, so a
  top-up is noticed before the next sweep; the probe's 2xx lifts the reading (`clear_sweep_state`,
  conditional on the reading it was admitted under) until the next sweep.
- A free route (catalog `cost.type: free`) spends no balance, so the provider's balance row and the
  sweep's reading neither refuse it nor take its 2xx as recovery; only its endpoint's own quota row
  applies. Otherwise a vendor answering free searches at zero credits erases the paid routes'
  strikes.
- A signature the call could not avoid (the strike itself, a probe through a lock, a free route)
  is not relayed on treg's shared key: when overflow did not serve it and it settled at zero, the
  caller gets the same typed 503 `provider_capacity_unavailable`, while the call's record keeps the
  provider's status and body. A routed call skips that provider. The light CLI still reads
  `X-Treg-Capacity: exhausted`, which older self-hosted servers sent on such a relayed answer.
- An expired guessed hold that is still dry opens again on its next two strikes, so a lock nobody
  lifts reopens about hourly.

**`signatures.py`** says what a provider's error body means for treg's account: `balance` / `quota`
mean exhausted, `burst` is smoothed but never exhausted, an `unknown` 429 is logged. A quota row
with no wait header takes its reset from the row's `resets`, else from the sweep. Wait headers are
parsed by format, never by provider; a 429 no row matched is a burst when the wait is at most 60 s
and a quota when longer. Exhaustion can arrive as any status, including a 2xx: the call path reads
a platform 2xx through the table too, so such an answer is released rather than settled, never
archived, counted as a strike, eligible for overflow and otherwise the typed 503. Bare HTTP 402
uses the shared balance signature. A row names what only treg's account causes (empty, unpaid,
deactivated, unverified), never an answer a request can draw: where a provider gives a wrong token
the same answer as a revoked one, the row stands only because no caller credential reaches the
provider on treg's key (a query or header credential the provider also reads is refused before
any hold, e.g. through the row's `platform_request`). A phrase the provider's answer may echo from
the request (a moderation error quoting the caller's input) is anchored to the provider's own
field. Two guards against the next unrecorded vendor:

- `unrecorded`: a 4xx no row matched whose body still names credits, quota or balance (generic
  nouns plus each row's `tripwire` phrase; a row's regex never joins by itself, since alternations
  like `insufficient|balance` would flag a caller's own error). It is never a mark, only an event
  and `capacity_signal=unrecorded` on `tool_called`.
- The coverage guard in `tests/test_capacity_overflow_routes.py` fails when a `platform_key_*`
  provider has neither a balance/quota row nor an entry in `_UNRECORDED_SIGNATURE` (a burst row says
  nothing about an empty account). Record an exhaustion body only from a real response.

`edge_block` is the odd one out: the vendor's CDN refused the request's shape (decided on headers,
never the caller's UA), so it exhausts, overflows and alerts nothing; it lets a chart tell a
bot-filtered UA family from a provider outage.

**Events.** `capacity {json}` lines (`events.py`, logger `treg.capacity_events`): `strike`,
`lock_opened` (written once, stored as the lock's `opened_at`), `lock_cleared` (`via` `probe` or
`sweep_probe`, `locked_s` from `opened_at`), `unrecorded`, `edge_block`, `rate` and `rate_observe`.
Each carries `provider`, `slot`, `endpoint_id`, `kind` and the upstream `status`, never the
vendor's body. A signature meeting an existing lock emits nothing; the `request` line
(`org-traffic.md`) carries every refused call. Overflow marks write no events. No alerts,
forecasts or recharge verification exist in code; alerting on these lines is deployment
configuration, and `OverflowSpend` must be watched directly.

## Protect: burst smoothing

`infra/upstream/limiter.py` (per-bucket spacer, bounded wait, in-process, no DB) plus one bounded
`retry-after` re-send for body-less GET/HEAD; see `architecture/proxy-model.md` § Burst smoothing.
Rates come from `_RATE_LIMITS` (provider-wide), `_ENDPOINT_RATE_LIMITS` (an endpoint with its
own allowance, its own bucket) and `_ENDPOINT_RATE_FAMILIES` (endpoints sharing one allowance, one
bucket under the family's name); the provider-wide rate travels in the published
`LatestState.rate_limit`, so the request path never reads the policy table. The spacer is not a quota gate: a call whose computed wait
exceeds `DEFAULT_MAX_WAIT_MS` proceeds, and a provider-wide rate is the tightest of the provider's
endpoint families. A concurrency allowance is not a rate and goes in `_CONCURRENCY`, never into the
token bucket.

## Protect: fair share of a provider's concurrency

A provider that caps the calls in progress on one account (`_CONCURRENCY`, read through
`view.concurrency_pool`) is shared by every team on treg's key. Where the account reports its own
cap (a collector's `concurrency`), the sweep publishes it as `LatestState.concurrency` and it replaces
the `_CONCURRENCY` default, per account; a failed read keeps the last reading, and one older than
`STALE_AFTER` gives way to the default. An endpoint family with its own
allowance (`_ENDPOINT_CONCURRENCY`: a name, a limit and its endpoints) has its own places, which
replace the provider's for those endpoints and do not draw from them. `fair_share.py` applies max-min fairness
on those places, DB-free, with no session open (platform tier only):

1. A free place with no one waiting is taken at once.
2. When every place is taken the call waits in one line; each freed place goes to the waiting call
   whose team has the fewest calls in progress, oldest first. No place stays empty while a call
   waits.
3. After `fair_share_wait_s` (0 turns the gate off) the call leaves as the typed `share_busy` 429,
   not charged. A routed job reads it as a child error and asks its next provider.

The place comes before the money. A metered call picks its account, spends its rate token and takes
its place (`service._share_place`) before the reserve, so a `share_busy` refusal opens no hold and
writes nothing to the ledger; only the call record is written. The exception is an endpoint a
stored answer may serve (`service._place_before_money`: the archive serves and the row is
`archive.markable`): a stored answer needs no place and is looked up after the reserve, so there,
and on a call that reserves nothing, the place is taken right before the relay and a refusal
releases the hold.

The wait in line stays: every place that frees goes to a waiting call, so a call that waits often
gets one, and nothing this process knows says beforehand that it will not. It sees its own line
and its own hand-outs, not the other processes' lines or when a running call will end. Only the
team ceiling (below) is certain, and it refuses at once.

A place taken before the reserve is bounded: one still unused after `service._IDLE_PLACE_S` (a
reserve queued on the team's balance) goes back to the line, and the call takes one again before
its relay. `_ApplicationRequest.use_place` hands the place to the relay block, whose `finally`
releases it once the answer is read; a reserve that refuses, fails or is cancelled returns it with
the unspent rate token, and `execute_call` returns whatever is left. A streamed free answer releases
when the relay block ends. A wait shows in `X-Treg-Smoothed` as `share_wait=<ms>` and counts in the
call's `duration_ms`.

The line is per process; the cap is per account across processes. With `TREG_KV_URL` set each
process asks the shared store for places (`infra/provider_concurrency.py`, one Redis sorted set per
account on the same Redis lease scripts as org concurrency slots), as many at once as it has free places and waiting
calls, and hands each landed place to the call rule 2 picks at that moment. A place that lands
after its call left, or a reply that arrives after the lease could have expired, goes straight
back. Leases are renewed while the call runs, so a crashed process frees its places within one
lease; expiry cannot stop a request already sent. When the store fails the process counts locally
and skips the store briefly; without `TREG_KV_URL` each process enforces the cap alone. Choosing an
account (`keyslots`) reads only this process's places.

The fewest-first choice is per process, so across processes a light team is not ahead of a heavy
one: a freed place goes to whichever process's request lands first. `TREG_FAIR_SHARE_TEAM_CEILING_PERCENT`
(0, off, by default) bounds that: with the shared store, one team holds at most `ceil(cap x percent
/ 100)` places of an account across every process, counted on a second lease key per account and
team (`<account>:team:<org id>`) through the same lease scripts. A call over its team's ceiling
leaves at once as `share_busy` (`ShareBusy.reason` "team_ceiling", its own message: "your team
holds its largest share of <provider>'s places"), so the remaining places stay for other teams;
other teams are not affected. The team request's time comes out of the same `fair_share_wait_s`
budget, so a slow store never makes a call wait past it. A cap whose ceiling would equal the cap, a store that fails, and no store leave the
account's own rule alone. The team request runs only while the account's last store request got an
answer (`_Pool.store_answered`). A team request that gets no answer clears `store_answered`, and
its call takes its place from this process's count, as inside the store-down window, instead of
also waiting on the account request; it never opens or extends that window, which the account
request alone owns. So a store that stops answering costs each call one wait at most. After
recovery, the ceiling returns from the second call in each process: the first asks the account and
sets `store_answered` again.

A lease whose acquire or release the store did not answer (a stall) is kept in a bounded list
(`provider_concurrency._unanswered`) and released again once the store answers a later request,
however old: after an outage longer than a lease the store still runs a queued acquire and stamps
it with its own clock. A release the store dropped would otherwise leave its place counted until
the lease ends; this holds for the account's places as well as the team's.

The list is drained by one background task (`provider_concurrency._drain`) with 4 requests at a
time, so a long list never crowds the shared client's connection pool. It stops at the first
request the store does not answer, keeps the rest, and starts again on the next answered acquire.

## Upstream connections: a bounded wait and a cap per provider

Every relayed call shares one pooled HTTP client per process (`bootstrap._lifespan`). A provider
that stops answering holds its connections until the read timeout, so without a bound its calls
fill the pool and every other provider's calls queue behind them. Two bounds apply to every tier:

1. The pool wait is its own short timeout (`TREG_UPSTREAM_POOL_TIMEOUT_S`, default 2 s), the
   handshake another (`TREG_UPSTREAM_CONNECT_TIMEOUT_S`, 10 s); the read timeout stays
   `call_timeout_s`. A call that cannot get a connection leaves as the typed 503 `upstream_busy`
   with `Retry-After`: nothing was sent, the hold is released in full, not charged.
   `TREG_UPSTREAM_MAX_CONNECTIONS` and `TREG_UPSTREAM_MAX_KEEPALIVE_CONNECTIONS` size the pool.
2. `infra/upstream/inflight.py` counts the calls in flight per provider in this process, after the
   fair-share place and before the outbound admissions, and returns the place when the relay block
   ends. `TREG_UPSTREAM_INFLIGHT_MODE` is `log` by default (a provider past
   `TREG_UPSTREAM_INFLIGHT_CAP`, default 50, is logged as `treg.upstream_inflight`, the call
   proceeds), `enforce` also refuses past the cap with the same `upstream_busy` answer, `off`
   counts nothing. The count is per process, DB-free, and does not meter or route anything.

## Protect: a shared rate window, observed everywhere, enforced where listed

The smoother is per process and never refuses, so every further process adds its own allowance.
The shared window holds a declared rate across processes. It observes every bucket, so the declared
numbers are checked against what providers actually serve, and refuses only on the buckets an
operator lists once those numbers hold.

`TREG_PROVIDER_RATE_MODE` = `off` (default) | `observe` turns it on; `TREG_PROVIDER_RATE_ENFORCE`
names the buckets it refuses on (`view.rate_bucket` keys without the `#account` suffix,
case-insensitive, so one name covers every treg-owned account of that bucket; startup warns
`event=provider_rate_enforce_unknown` for a name this build declares no rate for). Either needs a
Redis `TREG_KV_URL`, and an enforce list needs `observe`; `Settings` refuses to start otherwise.

- A platform call about to go upstream (not an archive hit, never an own key) asks
  `infra/provider_rate.admit` inside relay's `before_outbound`, after relay's own pre-send refusals,
  so a call relay refuses takes no room. It runs after the smoother's wait.
- One sorted set per bucket and window length (`treg:provider-rate:v3:<bucket>:<window_ms>`),
  expiring by the store's clock: a changed limit judges the same members, a changed length starts a
  new window. A refusal adds no member, so the admitted count is what the provider sees.
- A store fault or a reply slower than 200 ms is `unknown`, never refuses, and skips the store for
  5 s in that process; then one call probes while the others still skip, and only that probe
  closes the breaker.
- On an enforced bucket a full window refuses before sending: the typed `provider_rate_limited`
  429 ([api](../interface/api.md)), `Retry-After` rounded up from the oldest member's expiry, hold
  released, the smoother's token given back, `refused_by=capacity` on its record. Overflow then gets
  its chance as for a provider's burst 429 (forced trigger `burst`); when it does not serve, the
  caller still gets the rate refusal. A routed job records the candidate `skipped` without spending
  its error budget.
- A routed child on treg's own key whose answer the signature table marks `balance` or `quota`
  (treg's account out of money or out of its period allowance, e.g. LeadOcean's 429 "Fair-use pace
  reached") is likewise `skipped` (its typed `provider_capacity` refusal), never an error: one
  used-up account beside providers that answered "nobody" leaves the call a 200 miss, not a 502.
  A provider that is down (5xx) is still an error, so a failed routed call stays free.
- A capacity probe (`probe_lock_id`) and a team's poll of its own job (`free_owned_poll`) are
  counted but never refused. The one `retry-after` re-send asks the window after its sleep; on a
  full enforced bucket it is not sent and the provider's first 429 stands.
- With an org/endpoint quota pending, the window is asked first: a rate refusal spends no quota,
  and a quota refusal gives its member back (`provider_rate.release`, awaited by
  `provider_rate.drain` before the store closes) and is not counted.

`rate_observe.py` counts verdicts (`admit`, `over`, `unknown`) against the provider's status (`2xx`,
`429`, `other`, `none`) or `refused`. Each process emits one `rate_observe` line per bucket and rate
about once a minute (`flush_worker`, started by every app role's lifespan when the window is on) and
at shutdown; `treg-worker` flushes when its command ends, and an abrupt exit loses unemitted counts.
Sum lines across processes. A large `over_2xx` says the declared rate is too low. `admit_429` says
it is too high only while `over_*` is near zero: refused-but-relayed calls still spend the
provider's allowance, and public-resource checks, compensating deletes and the worker's async polls
on the same key are not counted.

## Overflow routes - derived, never hand-written

**Overflow** = the same vendor endpoint served through a treg-owned aggregator account (Orthogonal
first, Monid second) when treg's direct account is out. It is a credential rung
(`platform-overflow`), not a vendor: not in the catalog, not searchable, no own key. The caller pays
the aggregator's real price with no markup, disclosed through `X-Treg-Cost-Micro` and
`X-Treg-Served-Via`.

- **`OverflowRoute`**: one row per tool and aggregator, under the id the tool had when first synced
  (a rename leaves it there), with a derived `enabled` and `disabled_reason`. Worker-owned; the call path reads it through `routes_view.py`.
  `overflow sync` and `overflow verify` are the only writers.
- **`routes.py` `eligible`** holds every rule: platform-eligible, not an async job (its task would
  live on the aggregator's account, where neither the caller nor the settlement worker can poll it;
  `routes_view.for_endpoint` also returns nothing for one before the next sync disables its row),
  policy allows overflow (`_NO_OVERFLOW`), same unit (a per-result price is accepted for a per-call endpoint returning at
  most one record), `ratio <= MAX_RATIO` or, for an endpoint free to us, an aggregator price at most
  `FREE_ROUTE_MAX_USD` (free routes still refuse when the account is dry), verified within
  `VERIFY_MAX_AGE`. `request_priced` admits the exact fixed-fee contracts in `_FIXED_DISCOVERY_PATHS`
  by an absolute ceiling instead of the ratio and with no per-request comparison: a per-request
  check refused small requests while serving larger ones, which callers read as a plan change. Such
  a fallback charges the aggregator's flat fee, including an empty page.
- **The seed** (`overflow_seed.json`) holds candidate mappings and verification evidence. Enabled
  routes decay without verification. A free-to-us vendor route still carries the aggregator's list
  price here (Apollo people search is `$0.002`/call): that figure is what catalog disclosure and the
  child reserve use; settlement still follows the aggregator's in-band charge. Verification records
  live in `tests/fixtures/aggregators/verification/`; `scripts/contactout_overflow_verify.py` renews
  ContactOut routes whose static catalog examples cannot.
- **Mark scope on a failed child** (`overflow.py`): only `aggregator_auth` and `aggregator_balance`
  mark `overflow:<aggregator>` for every provider. Everything else (the aggregator's account for
  this vendor dry, a vendor refusal, a `malformed` answer such as a 5xx or timeout) marks
  `overflow:<aggregator>:<provider>`, so one vendor's timeout never takes every other provider's
  fallback offline. A dead aggregator host still ends up marked, one provider at a time. The mark
  is immediate and flat, unlike the direct strike ladder: a relayed body carries no headers to tell
  a burst from a cap, and the caller already paid the aggregator's round trip.
- **`infra/upstream/aggregators/`** - the envelopes only: `build()` wraps the vendor request and
  `parse()` unwraps vendor status, body and real in-band charge, naming who to blame:
  `AGGREGATOR_SIDE` (`aggregator_auth`, `aggregator_balance`, `malformed`) marks the aggregator;
  `contract` (the aggregator's own per-request refusal, including Orthogonal's bare 400/422/404
  with no vendor data) is request-scoped: child released, nothing charged, no mark; `VENDOR_DRY`
  (from `with_vendor_verdict`, the one place a relayed body is read through the signature table)
  and `VENDOR_REFUSAL` (an otherwise unrecognized relayed 401/403) use the provider-scoped mark;
  `pending` is a Monid async run to poll. A valid Monid run envelope takes precedence over its
  outer HTTP status, because Monid mirrors relayed vendor 401/402/403: only a refusal with no run id
  proves the Monid key or balance failed. Fixtures are recorded bodies with PII hashed; every
  fixture round-trips. Keys are passed in and never read, logged or stored here.
- **`verify.py`** + `treg-worker overflow verify`: one cheap call per route through the aggregator
  (and directly when treg holds the vendor key), comparing shape fingerprints (keys and list/leaf
  markers, values ignored). A mismatch prints a bounded key-only structural diff with
  identifier-shaped keys replaced, never values. A route enabled or stamped before is a
  **renewal** held to `--renew-max-usd`; a never-verified pair is **discovery**, visited only under
  `--all` and held to `--max-usd`. One cap for both once let every renewal above the discovery cap
  decay with no way back, so keep them separate. Renewals go first, oldest stamp first, so the
  route nearest decay is reached before `--budget-usd` runs out; a route that does not fit is
  skipped, not the rest of the run.
- **Verify only stamps; `overflow sync` re-derives `enabled`.** Every verify must be followed by a
  sync: a route disabled by a failed verify is re-enabled only by that sync, and a route past its
  age keeps serving until a sync notices (the sync is the decay).
- **`verify.verdict`** decides what a verification means. `passed` stamps. `failed` disables, and
  only when the direct leg proved the request. `aggregator` (aggregator side, `vendor_dry`,
  unreachable) leaves the row untouched. `inconclusive` (no direct 2xx to compare, or still
  pending) never disables, but `direct_dry` with a relay 2xx still stamps: otherwise the next sync
  would decay the route precisely while treg's own account is dry. A failed route is a result,
  not a failed run; the run exits 1 only when treg's own aggregator key or balance was refused,
  every attempt was lost to the aggregator side, or nothing was attempted. It spends real money and
  runs as a worker job.

## Overflow: the child cycle

`application/call/overflow.py` is described in `architecture/proxy-model.md` § Overflow.
`TREG_OVERFLOW_MODE` = `off` (default) | `shadow` | `on`; the aggregator keys
`TREG_OVERFLOW_KEY_*` live only in service or worker secrets.

- **Daily budget.** `TREG_OVERFLOW_DAILY_BUDGET_USD` per aggregator per UTC day is a hard admission
  cap backed by `OverflowSpend`. Before an `on` call or a `shadow` probe reaches the network, a
  conditional atomic upsert reserves the route's estimate only if the new total fits. Completion
  reconciles to actual aggregator cost and counts the call once, including a vendor 5xx the
  aggregator charged but treg cannot pass on; known no-charge failures return the estimate. Once
  network I/O started, any outcome without a known fee (timeout, cancellation, crash) keeps the
  estimate: deliberately conservative, since it reduces later service instead of allowing excess
  prepaid spend. Both writes (`application/call/overflow_budget.py`) are short transactions of their
  own, never part of the child's settle.
- **The budget row is shared by every team**, so a burst must not queue for it. Each process writes
  each aggregator's row one transaction at a time, which bounds the connections waiting for it to
  one per aggregator per process, and a lock on one aggregator's row holds up nothing of another's;
  other attempts wait their turn without a connection. A claim waits at most `TAKE_WAIT_S` for the
  turn and `TAKE_LOCK_WAIT_MS` for the row, then gives up: the caller gets the provider's own answer
  (or, on a skip-direct call, the capacity 503). A spent budget is refused by a plain read, with no
  lock. Corrections run in a task of their own that nobody waits for (the answer is already
  settled, and the router and the idempotency record need it at once); those that end together share
  one write. The writer waits in the row's lock queue for up to `FLUSH_LOCK_WAIT_MS`
  (nobody waits for it), so a correction is written before any claim another process makes once the
  row frees: other processes cannot see this queue. One that still fails (no connection, a timeout)
  waits in memory and is tried again until written, backing off to `RETRY_MAX_S`; only in that gap,
  or in the moment between an answer and its correction, can another process admit against a total
  that is too low, as concurrent attempts always could. A claim also writes it before reading the day's total, puts it back if
  cancelled while writing it, and refuses while one that adds spend is still unwritten. A process that exits first
  leaves the estimate in place. Nothing carries over between calls, so claims succeed again as soon
  as the row is free.
- **Caller ceiling.** `MarketplaceCall.max_cost_micro` (a direct caller's ceiling or a routed
  child's remainder) is checked against the aggregator's estimate once the day is known to have
  room and before the budget claim, so a call that cannot be served never writes the shared budget
  row, and a spent budget is still answered with the capacity refusal. A refusal leaves no claim and no
  child hold (`architecture/money.md`).
- **Advisory.** An unexpected budget, adapter, mark or settlement failure is logged, any child hold
  is released, and the caller gets the direct vendor response (or, on a skip-direct call, the
  original `provider_capacity` 503). Cancellation and typed call failures still propagate.
- **Shadow** probes log route and shape and write a child audit row with
  `credential_tier=platform-overflow` and `error_response="treg overflow: shadow"`.
- **Team opt-out.** `Org.platform_overflow_disabled`, exposed as `platform_overflow` on
  `GET/PATCH /orgs/{id}/settings` and `treg org overflow [on|off]`, is honoured before any
  aggregator is contacted on both entry points (the post-failure child cycle and the resolver's
  skip-direct rung); an opted-out team gets the typed 503. `llms.txt`, `skill.md`, `README.md` and
  `USAGE.md` describe what treg may do and how it discloses it; keep them in step.
