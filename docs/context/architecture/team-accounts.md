---
title: Team accounts - treg's account at a provider, one per team, opened by treg
status: building
sources:
  - src/treg/application/team_accounts.py
  - src/treg/domain/team_accounts.py
  - src/treg/infra/agentline_accounts.py
  - src/treg/alembic/versions/0161_team_account.py
  - src/treg/application/team_account_events.py
  - src/treg/routers/team_accounts.py
  - src/treg/routers/provider_resources.py
  - src/treg/domain/provider_resources.py
  - src/treg/alembic/versions/0162_team_account_event.py
  - src/treg/application/team_account_sweep.py
  - src/treg/alembic/versions/0163_team_account_sweep.py
  - src/treg/application/provider_resources.py
  - src/treg/application/call/resource_facts.py
  - src/treg/domain/plugins/computesdk.py
  - src/treg/infra/computesdk.py
  - src/treg/alembic/versions/0168_provider_resource_facts.py
related:
  - architecture/proxy-model.md
  - architecture/auth-secrets.md
  - architecture/money.md
  - architecture/catalog.md
  - architecture/end-user-connections.md
  - ops/capacity.md
---

# Team accounts

Some providers let a reseller open **sub-accounts**: a separate account per customer, with its own
key, its own data and its own limits, while the usage is charged to the reseller's main account.
A **team account** is one such sub-account that treg opens for one team, on treg's main account at
the provider. It is still **treg's account**: treg pays the provider, the team pays treg from its
balance, the team never sees the key. It exists so that the provider, not treg, keeps one team's
objects away from another's.

The first provider is AgentLine (phone numbers, calls, texts for AI agents). Its sub-account API:
create, get, list, rotate key, close; usage of every sub-account is billed to the main account; a
team key sees only its own agents, numbers, calls and messages (another team's id answers 404).

## Why not one shared key

On one shared key every team's numbers, calls and transcripts live in one provider account.
treg would have to prove ownership on every row (`managed_resource`, `resource_ownership`), keep
every list endpoint off treg's key or filter it, and one missed row would show one team's phone
transcripts to another. One team's abuse would also get the whole account flagged, and the
provider's per-account limits would be shared. A team account makes all of that the provider's
isolation, which it already enforces.

## The model: treg's key, with the team's account injected

The call is **tier `platform`**, and everything treg's key already does applies unchanged: the
hold and settle, the shared-key rewrites, the out-of-money mapping to 503
`provider_capacity_unavailable`, capacity, `ProviderResource` and task pinning. Only the value the
relay injects differs:

- A provider marked `team_accounts` (`OAuthProvider.team_accounts`) gets platform bindings that
  also carry `team_account: true`. The relay injects the calling team's key for such a binding and
  never the provider's main key: with no team key in hand it refuses `injection_failed`. A row that
  names its account (`platform_account: primary`) is served by the main key instead; that is how a
  main-key-only action is sold (below).
- The team's key is opened once per call, after the database phase ends and before the hold
  (`application/team_accounts.hold_key_for_call`), and handed to the relay in a context variable for that
  call only. It never reaches a binding, a task record, a log or the archive; failure evidence
  masks it like any injected credential.
- The account is chosen by team, so the `key_slot` stays the primary: capacity, smoothing and
  pinning read the main account, which pays for every team account. A 402 on any team account means
  treg's main balance is out, for everyone. Objects a team created are pinned by the team itself:
  its calls only ever carry its own key, and the async worker opens the key of the task's team.
- A team's own key (BYOK) still wins, is never metered, and is relayed unchanged, except on a call
  that names a resource made on the team account, where the row declares `managed_resource`: that
  runs on the team account ([proxy-model](proxy-model.md), "Own key and a resource on treg's
  account"). A team account is not the team's own key: the team cannot paste, read or replace it.
  The own-key fallback never starts on such a provider (`own_key_fallback_offered`): the team account is another account,
  with none of the objects the team's own key names.
- Limits the provider sets on its sub-accounts hold on every team account: AgentLine ends an
  outbound call from one at 5 minutes, which is what bounds a call's hold.
- **The archive.** A platform answer is normally public (one team's fetch may answer another's),
  but a team account's answer is that team's alone. Calls on a team account are neither served
  from nor recorded into the archive, and the provider's rows declare `cache: forbidden` as well.
- Overflow: the provider stays out of it (`_NO_OVERFLOW`).

## Storage

`TeamAccount` (table `teamaccount`), written only by `domain/team_accounts.py`:

| column | |
|---|---|
| `org_id`, `provider` | unique together while `status` is not `closed` (a partial index) |
| `external_id` | what treg sent the provider, `treg-<org_id>-<n>`; `n` counts the team's accounts there, because the provider never reuses a closed id |
| `account_ref` | the provider's sub-account id, recorded as soon as the provider answers |
| `sealed_key` | sealed with `credential_cipher` under the team's org (a value moved to another team's row will not open); blanked on close |
| `status` | `opening`, `active`, `closing`, `closed` |
| `lease` | who is talking to the provider about it now; taken over once `updated_at` is older than `LEASE` |
| `close_started_at` | when the first attempt to close it began, kept across retries |

`TeamAccountEvent` (table `teamaccountevent`), same writer: one row per provider event id, so a
repeated delivery is applied once, with the team it named (empty when no account has its
sub-account id), and its email's claim and when it went. Rows are kept 30 days by `received_at`.

It is not a `secret` row: team secrets are the team's own keys, listed and tiered as such.
The table has no foreign key and is not in `ORG_SCOPED_MODELS`: a deleted team's row must outlive
the team until the provider has closed the account.

## Opening an account

`application/team_accounts.hold_key_for_call`, from `execute_call` on a call whose bindings carry
`team_account` (`MarketplaceCall.team_account`): after admission and the own-key check, after the
database phase has ended, before any hold. Signing up, browsing the catalog, a call on the team's
own key and a refused call open nothing. An active account's key is read and unsealed; otherwise:

0. **Credit.** Only a team with money gets an account opened, wherever the money sits: on its
   balance (signup credit counts) or in its money allowance's hold, less what queued charges
   already spent (`money.allowance.credit_bound`). Being in the allowance rollout is not money.
   Otherwise 402 `team_account_needs_credit`, uncharged, and
   nothing is opened, so throwaway teams cannot fill treg's main account with empty sub-accounts.
   A team that already has an account keeps using it at any balance; its free calls still work.
1. **Claim** the row in a short transaction: a new `opening` row with the next `external_id`, or an
   `opening` row whose lease has run out. A concurrent first call loses on the unique index, or
   finds the lease held, and answers 503 `team_account_opening` with `Retry-After`, uncharged.
2. **Create** the sub-account with the main key, no session open, and record its id under the
   lease. If the provider answers that it exists (an earlier attempt created it and never stored
   the key), **rotate** its key instead: the provider shows a key once, and nothing held the old one.
3. **Seal** the key and store it with `active`, only if the lease is still this attempt's. A lost
   lease answers 503 `team_account_opening`; the process that took it over rotates the key.
4. A refusal releases the lease at once (503 `team_account_unavailable`, uncharged); a crash leaves
   it to run out. The next call retries with the same `external_id`.

The async worker polls a team's task with that team's key (`key_for`, never opening one): a team
with no account left fails the poll like any unreachable one.

## Team resources

Isolation does not need `managed_resource`, but the team's view does: Team resources
(`/orgs/{id}/provider-resources`) lists only `ProviderResource` rows, and AgentLine's own dashboard
shows none of a sub-account's objects to the main login. So the rows that create and end durable,
paid objects declare it anyway: `numbers.buy` creates a `number`, named by the phone number in its
answer (`name_from` `in: response`), `numbers.release` deletes it, and `agents.create` /
`agents.delete` do the same for an `agent`. A number the provider releases on its own (not renewed,
or the account closed) leaves its row until treg reads the provider's `number.released` event.

Renewal dates and inbound credit are not stored: inbound calls spend the credit with no treg call,
so a copy would go stale. `GET /orgs/{id}/provider-resources/status`
(`application/provider_resources.statuses_for_caller`) reads each active number live with the team's
own key (`key_for`, never opening an account), after its one short session has closed. It is a
management read, not a call: it is neither billed nor in the call history, and it is not a way into
a call. Up to 100 resources are read per request, four at a time. Each row reports its own error. A
reader per (provider, kind) turns the provider's answer into a `Reading` (a date it lapses on, a
prepaid balance, the thresholds), and `domain/provider_resources.alerts` makes the warnings:
`danger` once it lapsed or its funded balance is used up, `warn` when it lapses within a week or
the balance is low. For an AgentLine number those are `renews_at` (released three days after),
and `inbound_remaining_usd` of `inbound_cap_usd`: under $1 is low, and under one minute of calls is
used up, which blocks incoming calls. A number never given inbound credit warns of nothing. Another
provider's resource joins by adding its reader.

### A resource that ends by itself

A ComputeSDK sandbox is made on treg's one shared account, so `managed_resource` is what keeps teams
apart there, and it ends when the lifetime the team paid for is over, with no call to say so. Its
row holds two facts the provider's answers state: `expires_at` and `details` (host, size, CPUs,
memory, lifetime). `application/call/resource_facts.py` is the one place a (provider, kind) gets a
reader; a create, a `read` and an `update` learn from their answers, a `use` never does, because its
answer is the sandbox's own content. An answer that states no facts changes none, and never undoes a
create that was paid for.

- **Over is computed, never written.** The row stays `active` past `expires_at`, so the team can
  still read it; `provider_resources.list_for_org` leaves it out unless `include_ended` asks for the
  latest 200 (the dashboard does, behind "Show ended"). Deleting one early moves `expires_at` to
  now. `view` adds `state`, `expires_at`, `seconds_left`, `details` and `paid_micro` to such a row
  only: every other resource keeps its shape.
- **`paid_micro`** is what the ledger took for the calls that paid for it (`money.charged_micro`, a
  charge still queued included): its create and each extension (`details.calls`, not shown). It is null
  when one of them has no charge on record.
- **The status read** uses the key of the treg account the row was made on (`key_slot`), not a team
  account, and keeps what it learns. Running out is what was paid for, so it warns of nothing.
- **Every request about a sandbox carries the team's client code** (`client_header`,
  [proxy-model](proxy-model.md)), the status read and the delete of a create treg could not record
  included: ComputeSDK can refuse a request without one, or for another customer's sandbox.
- **Prices.** ComputeSDK bills by the second for as long as a sandbox runs; treg bills the whole
  lifetime when it starts, at the rate of the host it landed on (`plugins/computesdk.py`), and each
  extension when it is added. Nothing bills a sandbox later, so its lifetime must be bounded:
  `computesdk.create` requires one, and refuses on treg's key every field that reaches an object of
  the account itself, changes who pays, or that treg has not read yet.
- **Own keys.** The create row sets `own_key_fallback: false` ([proxy-model](proxy-model.md),
  "Own-key fallback"). A sandbox made on treg's key is used, extended and destroyed there also once
  the team has its own key (same file, "Own key and a resource on treg's account").

## Provider events

AgentLine posts events about the sub-accounts to one webhook set on the main account,
`POST /team-accounts/agentline/events`: a number's renewal is due (three days ahead), its inbound
credit is used up, or it was released. `X-Webhook-Signature` is the hex HMAC-SHA256 of the raw body
under the secret AgentLine returned when the webhook was set (`TREG_AGENTLINE_EVENTS_SECRET`);
without that setting the route answers 404. AgentLine's own `webhook.test` event names no account:
once its signature checks, it is answered 200 with nothing stored or emailed.
`application/team_account_events.receive`:

1. Records the event by its id in one short transaction; a repeated delivery applies
   nothing again (but see 3 for its email). The sub-account id names the team; an event no account has is recorded and
   acknowledged, so the provider stops retrying it.
2. `number.released` tombstones the team's `number` in Team resources.
3. A renewal that is due or inbound credit that is used up is emailed to the team's owner (an
   admin when no owner), after the commit, with no session open: the team never sees the
   provider's own mail. The delivery first claims the email on the event (`email_claimed_at`)
   and records `emailed_at` once Resend accepts it, with one Resend idempotency key per event.
   An email not sent leaves the claim released and answers 503, so the provider delivers again;
   any later delivery of an event whose email never went out (a crash after the commit) sends
   it, and one that finds another's claim still live answers 503 until the claim runs out.

## The sweep

`treg-worker team-accounts sweep` runs hourly (`close` is the same command under its first name).
`application/team_account_sweep.sweep` runs four steps in turn, each its own short sessions with no
session open during provider or Resend I/O, each bounded to ten minutes; one that fails is reported
in the run's JSON and the next still runs.

1. **Close** (`close_gone`) the accounts of deleted teams: team deletion removes the `org` row and
   leaves `teamaccount`, so the run finds them with `NOT EXISTS`, at most `--limit` (50) a run. Each
   is claimed `closing` under the same lease as opening (`close_started_at` set on the first
   attempt), closed at the provider with the main key, then recorded `closed` with its key blanked.
   Closing releases the account's numbers and revokes every key it had, including any it minted
   itself. An account whose id was never recorded is found again by creating its external id,
   which answers with the existing id; one the provider already closed, or no longer has (404), is
   recorded closed. A refusal releases the lease and a later run tries again, the least recently
   tried first, so one that keeps failing never holds back the others. Until it closes, a deleted
   team's numbers can still take inbound calls on their prepaid credit, which treg already paid.
2. **Catch up** the events the provider gave up delivering, where the webhook secret is set. The
   provider retries a delivery for many hours, so this is a safety net. Its event list (main key,
   newest first) is read page by page back to two days (`CATCH_UP`, at most ten pages of 100); an
   event not delivered with no attempt left, not `webhook.test`, and not finished goes through the
   same handler as a delivery. Finished means recorded with nothing owed: one recorded whose email
   never went out (Resend refused it, say) is sent by a later run, once. One event failing, for any
   reason, never stops the others. A late renewal notice first reads the number live
   (`provider_resources.status_reader`, with the team's key) and is not sent for a number since
   released, gone, or renewed (its renewal date more than ten days past the notice); when the
   number cannot be read, the team is told anyway.
3. **Delete** events received more than 30 days ago (`KEEP_EVENTS`, far longer than the catch-up
   looks back, so no event is applied twice for having been deleted), 1,000 at a time by the
   `received_at` index, at most 50 batches a run, each its own transaction.
4. **Count** the accounts still not closed a day after their first attempt (`failing_closes`). The
   run exits 1 only then, so the scheduler alerts on a close that keeps failing and not on one
   failed hour; it exits 0 again once the account closes.

## Inbound credit: a main-key row

A number takes incoming calls and texts only while it has prepaid **inbound credit** left, a
running total that never resets and that only the main key can raise; a new number starts with
none. `agentline.numbers.inbound_credit.add` is an ordinary catalog row served by the main account
(`platform_account: primary`), so no team account is opened for it and the caller's request is
relayed as sent:

- The main key reaches every team's numbers, so the ownership check is what keeps one team from
  paying into another's: `managed_resource` `use` on its `number` refuses, before anything is
  sent, a number the team did not buy through treg's key.
- The amount is the hold (`reserve.money` on `increase_by_usd`, above 0 and at most $50), and with
  no `settle` the hold is the charge: the team pays exactly the credit it adds. A retry AgentLine
  recognises by `idempotency_key` answers `applied: false` and is free (`bill.free_when`).
- `platform_check: {plugin: agentline.inbound_credit}` accepts only `increase_by_usd` and
  `idempotency_key`: `cap_usd` would set the total itself, which no hold can price, and
  `platform_query: declared` keeps it out of the query too. Every team's idempotency keys share
  the main account's namespace, so a key must start with the number's own id and a colon: one
  team can never be answered with another's stored result.

AgentLine bills treg's main balance for inbound use as it happens, up to the credit.

## Which endpoints are rows

On a team account every AgentLine endpoint the team could use on its own account is a row, lists
included, because the provider scopes them to the sub-account. That covers the agents' own call
and message webhooks (`/v1/webhooks`, whose answer returns the team's signing secret) and the live
help endpoints (`listen`, `standby`, abilities), which hold a request open up to 50 seconds, inside
`call_timeout_s`. Never rows: key management (`/v1/auth/*`, which lets a team key mint more keys),
setting a number's inbound total outright (`cap_usd`), the sub-account and billing-webhook admin
routes, and
top-ups.

## AGENTS.md

- Non-negotiable 4, the request bullet: the injected credential may be the caller's team account.
- Non-negotiable 1: a team account is not the team's own key, and a resource made on it is one of
  that rule's exceptions.
- Non-negotiable 6: no new way into a call and no new team-level control; every entry reaches a
  team account through `execute_call` or the async worker, which both open the team's key.

## Open questions

- Answers on team accounts carry the main account's balance (`balance_remaining`,
  `balance_after_charge`, the 402's text). Relayed as received; the provider is asked to drop them
  for sub-accounts.
