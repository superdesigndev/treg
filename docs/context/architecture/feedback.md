---
title: Feedback - private intake for problems and suggestions
status: shipped
sources:
  - src/treg/feedback_contract.py
  - cli/internal/commands/mark.go
  - src/treg/domain/feedback/__init__.py
  - src/treg/domain/feedback/reports.py
  - src/treg/domain/feedback/reviews.py
  - src/treg/domain/feedback/marks.py
  - src/treg/domain/feedback/verdicts.py
  - src/treg/domain/feedback/review_codes.py
  - src/treg/application/review_judge.py
  - tests/test_review_judge.py
  - src/treg/domain/feedback/body_view.py
  - src/treg/application/review_body_pilot.py
  - tests/test_review_body_pilot.py
  - src/treg/application/review_body_audit.py
  - src/treg/application/review_answers.py
  - tests/test_review_answers.py
  - src/treg/alembic/versions/0128_review_answer_basis.py
  - tests/test_review_answer_basis_migration.py
  - tests/test_review_body_audit.py
  - src/treg/domain/feedback/comparisons.py
  - src/treg/hints.py
  - src/treg/config.py
  - src/treg/routers/call.py
  - src/treg/application/call/invite.py
  - src/treg/application/call/notice.py
  - tests/test_team_notice.py
  - src/treg/application/review_targets.py
  - src/treg/infra/kv.py
  - src/treg/application/feedback.py
  - src/treg/routers/feedback.py
  - src/treg/alembic/versions/0025_feedback.py
  - src/treg/alembic/versions/0026_callreview.py
  - src/treg/alembic/versions/0030_feedback_handling.py
  - src/treg/alembic/versions/0137_compareattemptday_spent.py
  - src/treg/alembic/versions/0139_callcomparison_jev.py
  - src/treg/alembic/versions/0105_callmark.py
  - src/treg/alembic/versions/0115_callcomparison.py
  - tests/test_feedback_handling_schema.py
  - src/treg/web/feedback.md
  - tests/test_feedback.py
  - tests/test_reviews.py
  - tests/test_marks.py
  - tests/test_endpoint_verdicts.py
  - tests/test_hints.py
  - tests/test_kv.py
  - tests/test_kv_pool.py
  - tests/test_compare_compat.py
  - tests/test_compare_spend_migration.py
  - tests/test_callcomparison_jev_migration.py
related:
  - architecture/data-model.md
  - architecture/mcp-oauth.md
  - architecture/super-admin.md
  - interface/skill.md
  - interface/cli.md
---

# Feedback

`FeedbackIn` takes `category` (`FeedbackCategory`), `message`, optional `call_ids` and optional
public `endpoint_id`, and rejects extra fields. Free text is not sanitized: the privacy guidance asks
callers to replace sensitive values and omit raw payloads. Guidance invites reports of small
friction even after a workaround, asks for references in `call_ids` (CLI `--call-id`), and tells the
agent to continue its task after reporting once.

`POST /feedback` (`require_member`) commits the report and the
per-team rate-limit hit in one transaction before acknowledging 201 (a report that has to wait for
[old calls](old-calls.md) takes its hit afterwards, so one refused with a 503 spends none). It spends no balance, calls no
provider and never goes through the best-effort audit writer, so a storage failure cannot produce a
success acknowledgement.

A sponsored call's id (`sf1_`, [policy-extensions.md](policy-extensions.md)) names nothing treg
kept. `/feedback` keeps one in `call_ids` as named but never looks it up, so it is never verified;
the other ids are checked as below. `/reviews`, `/marks` and the MCP `review` and `mark` tools refuse
one as `call_id` with a 400 that says why, before any database read.

`call_ids` and `endpoint_id` stay claims. `verified_call_ids` is the subset found in the submitting
team's `CallRecord.call_ref`, `LedgerEntry.call_id` or a still-queued `CallCharge.call_id`; no
cross-team lookup runs. A pinned caller verifies only against rows carrying its own pin (on the
ledger the `reserve` entry, or an allowance call's `settle` entry or queued charge, carries
`meta.tags`), and its report is stamped with that pin (`Feedback.tags`). Missing audit records never
reject a report (a reference found nowhere here while [old calls](old-calls.md) cannot be read is
a 503 to retry, so it is not stored as unverified), and verified provenance does not make the problem true. Intake never ranks providers
or adjusts charges.

`GET /feedback/{id}` is team-scoped (404 otherwise), narrowed by pin like `/calls`.
`GET /admin/feedback` is superadmin-only on the admin pool. There is no external notification, issue
sync or public feed. `Feedback` is in `ORG_SCOPED_MODELS`.

The team `/mcp/` exposes `feedback` (relays to the same HTTP intake).
`skill.md` links `{BASE}/feedback.md`, the one document with
syntax and privacy guidance; CLI help and MCP share `FEEDBACK_DESCRIPTION`. Self-hosted submissions
stay on the configured registry.

## Internal handling storage

`FeedbackHandling` (one row per report; absent means open, unassigned, version zero) and
`FeedbackHandlingEvent` (append-only history, unique `(feedback_id, version)`) hold internal
processing apart from the original `Feedback`. Both cascade from `feedback.id`, so deleting a report
or its team removes its handling history.

This repository owns only the models and migration. The private admin's handling store is the only
runtime writer and owns the state/history transaction, optimistic version checks and DB grants;
public intake and the call runtime never read or write these tables. Deploy the migration before the
admin service's grants and release; downgrading revision 0030 deletes all handling history.

## Call reviews

`POST /reviews` and `POST /marks` store `X-Treg-Client` as the same runtime
slug as `/call/`: lowercase letters, digits and hyphens, with the version suffix stripped and
the length capped. The slug records attribution.

`CallReview` stores one rating per `call_id`; reviews never create feedback reports.
`application.feedback.submit_review` looks up the reference only in the caller's team audit records,
narrowed to its pin (a foreign reference is 404, never an oracle). A missing audit record is a
retryable 404, including ledger-only evidence, which lacks the attribution a review needs. Own-tool
calls are 400, and so is a maker reviewing its own listed hub tool. A routed parent is attributed to
its latest successful attempt's endpoint/provider (`<call>:r<n>`; an async attempt's polls,
`<call>:r<n>:p<k>` on the provider's job endpoint, are left out, since the review is about what was
asked; read within the parent's run, as `/calls/{id}/result` reads its children, see
[archive](archive.md)), keeping the parent as `routed_via`. `invited` is recomputed
at submission from a 2xx, non-cached, `platform`-tier record and the current sampling rate, so it
means "sampled, hence eligible"; the invitations sent are the `sample_weight` sum of `hint_attached`.
Volunteered reviews are accepted with `invited=false` and count through the team vote below. Retries
return the original id with `already_reviewed`; a unique index arbitrates races, and the savepoint
stays open until the application commit (SQLite deferred BEGIN). The sole writer is
`domain.feedback.reviews`. `GET /admin/reviews` is superadmin-only and excluded from OpenAPI; there
is no team read route.

## Call marks

A review is one opinion per call, often given before the answer is used. A mark is evidence: what
the caller found wrong, or confirmed right, after checking the answer. `POST /marks` takes
`call_id`, `basis` (`bounced`, `cross_checked`, `user_said`, `impression`), `items` (each a
`verdict` from `MARK_VERDICTS`, with an optional 0-based row `index` and `field`; no index means
the whole answer), optional `checked`, `evidence_call_id`, a private `note` and `replaces`.

- **Append-only.** A team may mark one call many times as it learns more. A correction or
  withdrawal (empty `items`) is a new row naming the earlier mark it `replaces`, which must be the
  same team's, on the same call. An identical retry returns the original id with `already_received`,
  but only after the call is found in the caller's scope, and the hash includes the caller's pin, so
  a receipt never discloses another pin's call or mark; a unique `(org_id, content_hash)` index
  arbitrates races.
- **Attribution.** The call is looked up exactly as for a review (team and pin scope, retryable 404,
  own tools and a maker's own hub tool refused). The mark keeps the called endpoint, provider and
  credential tier. A routed answer can merge several children's rows, so a row index is the
  caller's view of the merged answer and is never credited to a child here.
- **What it can claim.** `checked` is how many rows the caller looked at, not a denominator: rows
  it did not mark carry no conclusion. Only rows marked with a verdict, `correct` included, do.
  `evidence_call_id` is checked against the team's own audit (`evidence_verified`) and never
  rejects a mark. `basis` is the caller's account of how it knows.
- **Surfaces.** The binary CLI's `treg mark` (the frozen Python CLI has none; its users POST
  `/marks`), the team `/mcp/` tool `mark` (relaying to the same intake; hidden from OpenAI's clients
  with `review`), `skill.md` and `{BASE}/feedback.md` ("Mark").
- **Rows on a review.** `POST /reviews` takes optional `rows` (mark items) and `basis` (default
  `impression`). A new review with rows writes one mark in the same transaction with `review_id`
  set, the review's attribution and no `replaces`; the response carries `mark_id`. Rows spend the
  team's mark allowance (`MARK_RATE_MAX`), so a review with rows over it is a 429 that saves
  nothing. A repeated review keeps the first, records no rows and returns the first one's
  `mark_id` (`marks.of_review`, filtered by the caller's pin like any mark read), so a lost
  response can still be corrected through `replaces`. The review's verdict ignores its rows. The team
  `/mcp/` `review` tool takes `rows`; its description is `REVIEW_ROWS_DESCRIPTION`, while the
  frozen Python CLI keeps `REVIEW_DESCRIPTION` and sends none.
- **A review riding on the next call.** The team `/mcp/` `call` tool takes an optional `prior`
  (`PriorReviewIn`: the previous call's `call_id`, `usefulness`, `reason`, `rows`) and posts it to
  `/reviews` with `client = "mcp-prior"` as a background task (`_PRIOR_TASKS`, given up after
  `PRIOR_TIMEOUT_S`), so it never fails or holds the call. `prior` accepts any value and is parsed
  inside the tool, so a malformed one (a string, a list, a bad field) is dropped instead of failing
  the call's argument check. An
  OAuth grant sees and sends it only with the `review` tool's scope (`treg:catalog`). `_PriorReviewGate` strips `prior` from `tools/list`
  for every credential outside `mcp_prior_review_rate` (a deterministic share of bearer tokens,
  never an OpenAI client); a `prior` sent outside the share is ignored. The rate defaults to 0.
- **Private.** Marks are never published, quoted or folded into verdicts. `GET /admin/marks` is
  superadmin-only and excluded from OpenAPI. The rate limit is per team per hour, separate from
  feedback reports. The sole writer is `domain.feedback.marks`; `CallMark` is in `ORG_SCOPED_MODELS`.

## Review and feedback invitations

`application.call.invite.invitation(context, status, replayed, accepts)` runs in
`routers.call._relay_answer` before the response streams. The router skips invitation selection
on `X-Treg-Upstream-Failed`, classified metered buffered 2xx error responses
(`context.result_error`, including partial-error bodies and error-shaped misses whose
`results.classify` state is `"error"`, propagated through own-key fallback), and
`X-Treg-Served-Via: overflow:*` responses, so failed upstream
envelopes and overflow-relayed calls spend no invitation budget and never collide with MCP's
single hint slot. Unclassified, streamed, spooled, or unmetered own-key 2xx answers are not
body-classified on this path.
`hints.accepted_kinds` parses the invitation kinds a client displays from `X-Treg-Hints`.
An omitted header selects `LEGACY_KINDS` (review and feedback) for a named runtime and
`UNNAMED_KINDS` (feedback) for an unnamed caller. An empty header opts out of every kind.
The selection checks `custom`, `review`, `mark` and `feedback` in that order, skipping any
undeclared kind before spending its budget. Unknown tokens are ignored. `custom` is never in
`LEGACY_KINDS`: a client receives it only by declaring it.

The team MCP `call` declares only the invitation kinds the caller's scopes permit (`review`, `mark`,
and `feedback` need `treg:catalog`; team and identity tokens declare all three). OpenAI clients and `call_media` send an empty `X-Treg-Hints` and
spend no invitation budget. When the router attaches `X-Treg-Hint`, it emits `hint_attached`
(`kind`, `call_id`, `client`, `endpoint_id`, which is `treg.<capability>` for a routed parent;
a review adds `budget`, `main` or `extra`, and `credited_endpoint`, the endpoint its review would
be credited to) and adds `X-Treg-Hint-Text` for clients that sent `X-Treg-Hints`. A review also sets
`X-Treg-Review: requested` for older clients. The CLI prints the invitation on stderr and the
team MCP `call` renders it into its hint slot: `replay`, `overflow:*`, `upstream_failed`, and
refusals (`>= 400`) suppress invitations, while a clean 2xx `X-Treg-Result-State: empty` keeps its
no-match guidance ahead of the rendered invitation text.

**User notices** (`application/call/notice.py`) are the `notice` kind: one line for the person
behind one team, such as a refund. An operator leaves it with `PUT /admin/orgs/{org_id}/user-notice`
([super-admin](super-admin.md)); it waits in the key-value store (`user-notice:<org_id>`, one slot, the
newest wins) until a 2xx answer that is not empty, pending, replayed or a provider failure goes to a client
that lists `notice` in `X-Treg-Hints`, never on an end user's behalf. That read removes it, so MCP and the
CLI together show it once, and nothing checks that anyone read it. It is chosen before any
invitation and sent as `X-Treg-Hint: notice` with `X-Treg-Hint-Audience: user`; the team MCP returns it as `user_notice` and the binary CLI prints
`user_notice: ...` on stderr (`_treg.user_notice` under `--json`). `user_notice_sent` records the notice
id, team, call and client.

- **Review**: a direct catalog call on treg's platform key, or a routed parent (credited to the
  child that answered, as an uninvited routed review always was), 2xx, not replayed, not archive-served,
  sampled by `hints.sampled("review", call_ref)`, and within the per-team budget
  `kv.store().take("review-budget:<org_id>", review_budget_per_hour, 3600)`. Per-call sampling scales
  with volume, so the budget caps how often a busy team is asked. There is deliberately no
  per-endpoint cooldown. An own tool never qualifies, even if its name matches a catalog endpoint.
  A caller that names no runtime (`X-Treg-Client`) and sends no `X-Treg-Hints` is a script or
  backend with no agent reading the header: it is never asked (`hints.UNNAMED_KINDS`) and spends
  no budget, which stays for the team's agents' calls; it still gets the feedback hint. `invited`
  on a review does not recompute this, so such a review, rare, can still read as invited.
  With `review_target_reviews` > 0 the draw is targeted (`application/review_targets.py`): the
  endpoint a review would be credited to (a direct call's own, or a routed parent's latest
  successful child, which the router records as `route_summary["credited"]`; not `served_by`,
  since with `X-Treg-Route-Confirm` a later provider confirms the returned answer)
  is looked up in a per-worker snapshot of reviews per endpoint over `review_target_window_days`,
  each team counted at most `review_target_team_cap` times, refreshed every 10 minutes and read
  once at startup, each read bounded to 2 s (a slow read keeps the last snapshot, or the base
  rate before the first, and never holds a worker from serving). Below the
  target the rate climbs linearly from `review_sample_rate` toward `review_target_rate` (an
  endpoint with none); at the target it is the base rate. It is the same deterministic draw
  (`hints.sampled_at`), and the team budget still caps how many invitations a team receives, so
  targeting moves invitations toward short endpoints rather than adding work per team. The same
  snapshot keeps each team's own count per endpoint: a team already holding
  `review_target_team_cap` reviews of an endpoint is not invited there again (rate 0) until older
  ones leave the window, since the ranking counts no more per team, so its budget goes to
  endpoints where its review still counts; a team holding none is invited at least at
  `review_target_new_team_rate` (0 = no floor), because a ranking needs many teams per endpoint.
  Both act on the snapshot, so a team can receive a few more invitations in the minutes before
  the next refresh. A busy team spends its budget within minutes of each hour on whatever it
  calls most, which leaves short endpoints uninvited however high their rate. So once
  `review-budget:<org_id>` is spent, a sampled call whose rate is boosted above the base
  (`review_targets.boosted`: its endpoint is short of the target, or the team is new to it at a
  floor above the base) may draw on a second budget, `review-target-budget:<org_id>` with
  `review_target_budget_per_hour` (0 = off). It only adds invitations, never moves the first
  budget's. Such a call tries both budgets in one store operation (`kv.take_first`, one Lua
  script under the one 200 ms optional deadline), so a slow store delays its response once. `invited`
  on a review recomputes with the snapshot of its moment, so near an endpoint's target it can
  disagree with the invitation sent. `hint_attached` records what was sent: `mark` and `custom` in
  full, `review` and `feedback` at `TREG_HINT_EVENT_SAMPLE_PERCENT` (default 1) with `sample_weight`.
- **Mark**: a successful, non-replayed, non-cached catalog call on any credential tier, a routed
  parent (`treg.<capability>`, which has no marketplace target) included, never an own tool, whose endpoint id equals or ends in `.<capability>` for one of `mark_hint_capabilities`
  (empty: every catalog call), sampled at `mark_hint_rate` and capped by
  `take("mark-hint-budget:<org_id>", mark_hint_per_hour, 3600)`. It asks for later work, once the
  agent knows. Its text travels in `X-Treg-Hint-Text`: one of `mark_hint_texts` (A/B variants,
  `{call_id}` filled, printable ASCII), chosen deterministically per call, or `hints.MARK_HINT`;
  `hint_attached` records the `variant`. The binary CLI prints the text and the team `/mcp/`
  renders it, so copy changes need no release; the frozen Python CLI ignores the kind.
- **Feedback**: any other successful, non-replayed, non-cached call that samples in at
  `feedback_hint_rate`, own tools included. It asks for nothing, so it has no budget.
- **Custom**: a configured campaign (`hint_campaigns`, a JSON list of `config.HintCampaign`, checked
  at startup) on a successful, non-replayed, non-cached catalog call, never an own tool. A campaign
  names its `clients` (`X-Treg-Client` values, default `mcp`), its `hosts` (each matched on the MCP
  host's lower-cased `clientInfo.name` or its user agent's product, with its own text variants:
  printable ASCII, at most `HINT_TEXT_MAX` characters, `{call_id}` filled), its `capabilities`
  (an endpoint id past its provider segment equal to one or starting with `<capability>.`, so the
  routed `treg.<capability>` counts too), a `trigger` and a `team_rate`; `orgs`, when set, limits it to those teams (a dry run on our own). Setting `require_answer: true` (default `false`) skips calls whose `answer_state` is `empty` (`X-Treg-Result-State: empty` or a routed miss with `route_summary["hit"] is False`) or `pending` (`X-Treg-Reserved-Micro`, `X-Treg-Route-Outcome: pending`, or `context.submission_pending` when an async submission body still awaits a terminal result rather than finishing on submission) before recording repeat days, spending the window budget or emitting `hint_eligible` (sync unjudged calls such as own-key or endpoints without result rules still read as `answered`; an async-only capability never fires with `require_answer: true`). Trigger `any` takes
  every matching call; `repeat_capability` keeps the team's days on that capability inside the
  window in the store (`hint-campaign-seen:`) and fires on a later day within `window_days`. Its text
  may name `{days}` (how many earlier days) and `{last_day}` (the latest, like `Dec 8`); startup
  refuses them on any other trigger, and `hint_eligible` records the count as `earlier_days`. `repeat_weeks` takes
  `work` instead of `capabilities`: kinds of work, each a name and its capabilities, and the name stands for the capability
  everywhere below. It fires on a day's first call of a kind of work the team also did in two of the three seven-day
  spans before this one, unless that call starts when the earlier days' did (a scheduled job). Its text may name `{weeks}`
  and `{work}`, `hint_eligible` records `earlier_weeks`, and nothing fires in a campaign's first two weeks, while the store
  fills. `exclude_agents` skips calls whose MCP user agent contains one of its strings, before any day is recorded. `audience: "user"` sends words written for the person: `X-Treg-Hint-Audience: user` makes the
  team MCP `call` return them as `user_notice` ([api](../interface/api.md)) instead of `hint`, where agents often report
  an instruction as an injection and drop it. Such words state facts and order nothing. A fired trigger takes
  the once-per-`window_days` budget `hint-campaign-budget:<campaign>:<org_id>:<capability>` (`repeat_weeks`:
  `hint-campaign-budget:<campaign>:<org_id>`, one ask per team whatever the work), then
  the team's arm, `hints.campaign_treated` (a draw on the org id salted by the campaign, fixed per
  team), decides. Both arms emit `hint_eligible` (`campaign`, `arm`, `host`, `capability`, `answer_state`) and spend
  the budget, so control and treatment are the same population; only a treated team gets
  `X-Treg-Hint: custom` with its words in `X-Treg-Hint-Text` (one variant per team), and
  `hint_attached` adds `campaign`, `host` and `capability`. A control call falls through to the
  other kinds. Team MCP renders the words like a mark's; the Go CLI ignores the kind.

Before deciding, the router removes any `X-Treg-Hint`, `X-Treg-Hint-Text`, `X-Treg-Hint-Audience` or `X-Treg-Review` the
upstream sent (an own tool included): clients render that text as treg's, so it must be treg's.
The hook is best-effort: no database or body access, no change to the call service's exits or
writes; a fault can only lose the header. Sampling rates default to 0.

### The key-value store

`infra/kv.py` is Redis at `TREG_KV_URL`, or a bounded in-process dictionary when unset. Its tenants:

- Counters (`take`, one atomic `INCR` + `EXPIRE NX`; `take_first`, the same on each of several
  budgets in order until one has room, in one script) **fail closed**: a store that cannot answer is a
  spent budget, so an outage withholds review invitations rather than flooding a team; `hint_attached`
  dropping to zero is the signal. Counter calls have their own short outer deadline because the router
  awaits them before returning, and must not inherit the money lease budget. `use` is the same count
  returned as a number, or `None` when the store cannot answer; `take` is built on it, and
  [policy extensions](policy-extensions.md) reach it only through `policy.count_use`.
- [Money admission](money.md#optional-admission-before-the-settlement-session) leases
  (`acquire_lease`, `renew_lease`, `release_lease`) report contention, lost ownership, unavailable and
  `deadline_expired` distinctly and fall back to database protection on store failure. Acquisition
  never retries an unavailable result; cleanup uses the original token even when the SET reply was not
  observed. The local store reports leases unavailable rather than claim cross-process exclusion.
  Lease failure diagnostics are bounded in-memory counts drained by the money diagnostic runner; they
  never retain exception messages, keys, owner tokens or store URLs.
- Call event sampling (`count_call_events`, `restart_call_events`): best-effort counts; a fault
  samples the calls ([data model](data-model.md), "Call sampling").
- Org admission and quotas: [org-flow-control](org-flow-control.md),
  [org-endpoint-quota](org-endpoint-quota.md).
- Routed child health (`note_route_health`, `read_route_health`, and a `take` for the probe turn):
  best-effort time buckets that expire with their window; a fault loses a count or reads as no
  evidence ([catalog](catalog.md), "Child guards").

New tenants add narrow methods, never a generic get/set surface. `/admin/kv` reports `configured` and
`reachable`.

Connections. Each process holds one bounded pool (`TREG_KV_MAX_CONNECTIONS`, default 100, the
ceiling redis-py's default pool already had: a full pool sends money allowance takes back to a
per-call database reserve, so lowering it waits for the counts below). An
operation that finds every connection busy waits up to `TREG_KV_POOL_WAIT_S` (default 0.5 s) inside
its own deadline, then reads as an unavailable store like any other fault, so each tenant's
unavailable policy above applies and a full pool never fails a request. A connection unused for
`TREG_KV_IDLE_CLOSE_S` (default 60 s) is closed the next time any connection is returned, so the
count the server sees falls back after a peak; a process with no store traffic at all keeps what
it has until it exits. Operations that found the pool full are counted per process and logged
as `kv pool full: N operations waited for a connection, M gave up` at most once a minute; an
operation whose own deadline is shorter than the wait is counted as waiting only if it got one.
These settings and the store's socket timeouts win over the same names in `TREG_KV_URL`'s query
string. Size the pool as processes per instance times instances times
`TREG_KV_MAX_CONNECTIONS`, doubled for a deploy's overlap, against the server's client limit.
redis-py's default pool, used before, raised at 100 per process instead of waiting and never
closed an idle one.

## Compatibility for retired comparisons

The HTTP routes still require a team member. `GET /comparisons/next` accepts `compact` and
returns 204. `POST /comparisons` accepts the existing verdict body and returns 404, which
older CLIs treat as a missing comparison. The `call` output schema retains
the optional, nullable `compare` property; call results never populate it (leaving it `null` in
structured output).

The historical `callcomparison` and `compareattemptday` tables remain in the schema.
Archive erasure removes a team's historical rows through `comparisons.delete_for_org`,
and team deletion covers them through `ORG_SCOPED_MODELS` and `ORG_ROWS_WITHOUT_FOREIGN_KEY`.
An erasure request about specific calls (archive.md, "Erasing specific call data") deletes the
team's comparisons, reviews and marks on those calls (`delete_for_calls`, `delete_ids`): the one
case where a mark goes without a replacement row.

## Published verdicts

Model reviews lean toward `useful`, often precede actual use and use the scale differently, so a score
means something only between sibling endpoints of one capability: it is published per endpoint and
never rolled up per provider (a provider average mostly measures how hard its jobs are). Reviews do
not affect ranking, routing or `catalog_get` beyond being shown.

`domain.feedback.verdicts` folds the review window into `reviews` on catalog platform, provider and
endpoint responses (`GET /catalog/endpoints/{id}` also attaches it to each sibling, without quotes).
Rules a change must keep:

- One team is one vote per endpoint; a team's several reviews split its vote. This is what keeps a
  batch-rating agent from outweighing a team. `not_sure` is not a verdict.
- `teams` is a band (`TEAM_BANDS`), never the exact count: beside the shares an exact count would give
  a small group's votes away.
- Below `MIN_TEAMS` there is no `share`, only early quotes with `teams: 0`; with nothing quotable there
  is no `reviews` at all.
- Quotes: at most one per team (its latest), drawn in the proportions the teams voted rather than for
  tone, with verdict, month (never day) and `client`; no team, user or call is identified. The review
  tool tells agents reasons may be quoted publicly and to leave private data out, but agents still
  copy what they found: a reason carrying an email address, a phone number (nine digits or more) or a
  LinkedIn profile link (public, Sales Navigator or Recruiter) is never quoted (`verdicts.quotable`).
  Patterns cannot catch a name, so a reason is quoted only after Jev has judged it unlikely to name or
  identify a person (`person_p` below `verdicts.PERSON_P_MAX`, `verdicts.cleared`); a reason not yet
  judged is not quoted. Reasons are otherwise quoted as written.

Jev's judgements are written to the review row by `treg-worker reviews judge`, an hourly cron
(`application.review_judge`), once per review and in independent passes over the window:

- Privacy: each quotable reason gets `person_p` and `privacy_judged_at`.
- Attribution: each `partly` or `not_useful` review gets `primary_code`, an optional `secondary_code`
  and `codebook_version` (`domain.feedback.review_codes`, a fixed codebook the vendor report cards
  aggregate per endpoint), first from its reason alone. `code_basis` says what the codes were judged
  from: `reason` for a direct call's review, which may still be upgraded; `reason_final` for a routed
  call's (its rows cannot prove which answer the caller got) or one without a reason; `answer` once
  upgraded. A review with no reason is `NOREASON` without asking. A new codebook version re-judges
  only reviews coded under an older one, from their reasons, and the upgrade follows again.
- Praise (`judge_praise`): each `useful` review gets a code from `review_codes.PRAISE_CODES`, an
  optional second one and `PRAISE_CODEBOOK_VERSION` in the same columns; its usefulness, which never
  changes, says which codebook they are from. Most praise codes pair with a negative one, so a
  report card can set a praise and a complaint about the same thing side by side: ACCURATE with
  ACCURACY and RISKY, FRESH with STALE, RELEVANT with WRONG and PARAM, COMPLETE with PARTIAL and
  COVER, STRUCTURED with FORMAT, ACCESS with BLOCK and JS, CHEAP with PRICE; HONEST (a plain miss
  instead of a guess), FAST and GENERIC (useful, nothing specific praised) have no pair. GENERIC
  stands alone: it is never a second code nor takes one, and GENERIC with a named quality likely
  beside it is coded as that quality (`review_codes.NO_SECONDARY`). Generated
  media has no code of its own: following the prompt is RELEVANT and a faithful output ACCURATE,
  the axes its complaints are coded on (PARAM, ACCURACY), and never HONEST, which is only for a
  miss or an uncertainty flag. Praise is coded from the reason only and
  is always `reason_final`: an upgrade would read an answer per review, and useful reviews are
  most reviews. A blank reason is `NOREASON` without asking. Only
  the last `review_judge_praise_days` (28) are coded, newest first and at most
  `review_judge_praise_per_run` per run, which bounds the backfill when the pass is first turned
  on or the praise codebook changes; it runs last, on the time the other passes leave. A review Jev
  could not code steps aside so the cap never stays stuck on the same newest rows: an unreadable
  answer backs off from an hour to a week, a failed request waits an hour without counting a try,
  in `answer_retry_at` / `answer_attempts` (a useful review is never upgraded, so it has no other
  use for them; coding it clears both). The run reports `pending` (the whole window still uncoded
  when it starts), `selected` (its share) and `retry_later`.
  `review_judge_praise` off skips it (its rollback switch; codes already written stay, and a
  reader that wants none ignores `useful` rows).
- Upgrade with the answer (`judge_answers`): a direct call's review coded from its reason is asked
  again with the request and the shortened answer beside its reason (`application.review_answers`,
  `review_codes.body_code_question`), `review_judge_answer_batch` per request, each answer cut to
  `review_judge_answer_chars` (JSON that fits is shown as sent, and a shortened one keeps the vendor's
  own number text; a leading byte order mark does not stop JSON being read as JSON). The request is
  the one the archive keeps for the question, the first call's: its query is shown sorted
  (`review_answers.request_url`), its body only when the key proves it is this call's
  (`request_body`: no JSON body holding a fractional number or any object, which another call can share the key with), and
  `review_codes.REQUEST_NOTE` tells every judge, the blind audit too, that the order of parameters
  is not the agent's while every value shown is exact. The judge sees what this call's delivery is known to have had: its own
  status and the body (`review_answers.as_delivered`), with treg's own credentials for the
  provider masked first, since the judge is a model outside treg and a stored copy may still quote
  them (one on a row not marked `echoes_credential`, or kept before the archive masked answers;
  [proxy-model](proxy-model.md), "Answers that quote a credential"), and without the
  provider-reported charge the
  endpoint declares (whether this delivery kept it is not on file), read from a version of that
  answer that kept its bytes and still matches its content hash
  (`archive.resolve_result(prefer_bytes=True, verify=True)`). The reason codes become
  `reason_final` at once only on facts that will not change: the call row has no archive link, it
  came through `/table` (`CallRecord.surface`: a reshaped answer; an idempotency key keeps its
  surface, `IdempotentCall.surface`, and never replays on the other), it predates `review_answer_surface_since` (for a deployment with `/table/` on: when the last
  instance of a build that did not record the surface stopped serving), or the bytes are not UTF-8
  text. In the people opt-out's enforce mode a question or answer that names a person on the list
  is never sent to the judge either: the reason codes stand at once
  ([suppression](suppression.md#enforce-mode)); one that cannot be checked now waits like a failed read.
  Anything else that does not read now (the archive not written yet, a hash-only or gone answer, a
  failed read, object storage not configured here, the database unreachable, a corrupt or
  mismatched copy) is
  tried again from `answer_retry_at`, an hour doubling to a week (`answer_attempts`), and after
  `review_judge_answer_attempts` tries the reason codes stand; a review waiting its turn is not read,
  so it never holds back the others. Answer codes may replace this version's `reason_final`, so a run
  that read the answer wins over one that meanwhile gave up. The worker opens the archive's object
  store, and without its credentials logs that and runs on. `review_judge_answers` off skips the pass
(its rollback switch: 0128 stays). Each read gets only the time left before
  reading stops, which leaves a request's worth before the deadline, so what was read is sent; a read
  cut by that budget waits six hours without spending a try. Back-off writes hold only while the
  row still has the tries the run read, so concurrent runs never move it back. No request starts after the deadline.

Each answer is validated on its own (a Noul must be a number in [0, 1], a Choice one of the codes);
a failed request or an unreadable answer leaves that review unjudged for the next run, and one pass
failing never stops the other. A judgement is written only onto a review still unjudged, or coded
under an older codebook version (`domain.feedback.reviews`), so overlapping runs never replace or
downgrade an answer; no database connection is held across a Jev request.

`treg-worker reviews body-pilot` (`application.review_body_pilot`) is a dry run of coding with the
answer in view: it pages through the negative reviews, newest first, until it has read `--sample`
answers still on file, and asks Jev the codebook twice, from the reason alone (a fresh control: the
row is coded with the answer by the hourly judge) and with the request and the answer shortened by `body_view.shrink` (long strings cut, long lists kept to their first items
and a count, always valid JSON, every mark a cut leaves named in `body_view.MARKERS` and explained
in the question), and prints how its codes compare with the reason-only ones. Routed reviews are
counted as `answer_unconfirmed` and never compared (a batch whose second request would start after
the deadline is not sent and counts as `half_asked`; one cut before its first, `read_not_asked`): the audit rows cannot prove which answer the
caller got (a confirmed find returns the finder's answer while the review is credited to the
confirmer, `feedback.answering_child`; an upgrade returns another vendor's; a miss returns none),
and the route's `served_by` is not stored on them. A blank
reason is skipped; no Jev request starts after the deadline. It writes nothing and prints only
counts, code pairs and review ids, never a reason, request or answer.

`treg-worker reviews body-audit --pairs id:REASON[:CODE]=BODY[:CODE],...` (`application.review_body_audit`)
checks the pilot's changed codes with a stronger judge: for each review, Claude through the AI
Gateway (`ai_gateway_api_key`) sees the reason, request, shortened answer and codebook and picks
between the pilot's reason-only and body codings, shown as A and B in an order
fixed by the review id. It writes nothing, prints winners per code change and review ids only, and
starts no request once its spend reaches `--max-usd`.

Without `typesafe_api_key`, or with the cron suspended, nothing new is judged: new reasons are not
quoted, but reasons already judged clean keep being quoted. To stop quoting those too, revert the
gate in `verdicts.cleared`.

`application.feedback.endpoint_verdicts` caches the fold per process, summarized off the event loop
(it covers every review in the window); only the first fold is awaited,
later refreshes (`VERDICTS_TTL_S`) run in the background and a failed refresh keeps the previous fold
and retries sooner (`VERDICTS_RETRY_S`). Each refresh reads the whole window in every process, so a
short TTL costs the primary and the web processes more than fresher reviews are worth. With no fold the
router attaches nothing: an enrichment must never take the catalog down.
