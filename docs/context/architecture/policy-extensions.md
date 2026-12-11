---
title: Policy extensions - decision points a private abuse policy can plug into
status: shipped
sources:
  - src/treg/policy.py
  - src/treg/bootstrap.py
  - src/treg/application/signup.py
  - src/treg/application/call/admission.py
  - src/treg/domain/identity/promotions.py
  - tests/test_policy.py
  - tests/test_call_admission.py
---

# Policy extensions

Every defense mechanism is public, but the values it is tuned with need not be: a public threshold
is a target a farm script can pace under. A deployment may therefore keep its abuse policy
(thresholds, lists, scoring) in a private extension that plugs into fixed decision points.
An extension sees only what a point hands it and answers only with that point's outcomes, so it can
restrict but never grant what treg would refuse, move money or change a public limit. Without an
extension every point takes its public default, which is the behavior the rest of these docs describe.

## Contract (`src/treg/policy.py`)

- `treg.policy` is the only treg module an extension may import; an incompatible change bumps
  `POLICY_API_VERSION`.
- `create_app` loads every `treg.extensions` entry point last. A version mismatch, a failing
  `install`, or a name in `TREG_REQUIRED_EXTENSIONS` that is not installed refuses startup, so a broken
  build never serves without the policy its operator relies on.
- One handler per point; a second registration is an error.
- A slow, raising or out-of-range handler falls back to the point's public default. An extension
  failure is the operator's bug, not something a caller can provoke, so it must cost users nothing
  beyond treg's default. It is reported (`event=policy_failed`, fault component `policy`) with the
  exception type only, never the message, which might name a private rule. An extension that wants to
  be strict when its own state is missing decides that itself and answers normally.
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
entry type. A first-proof deferral is never re-asked, since a first proof happens once.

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
catalog row's `platform`, `funding`, the raw estimate) plus two facts read only for this point on the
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
